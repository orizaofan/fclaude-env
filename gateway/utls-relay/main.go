// Loopback-only uTLS + HTTP/2 outbound mimicry relay for fclaude gateway.
//
// Accepts decrypted HTTPS requests from local mitmproxy on 127.0.0.1:18080
// (authenticated via per-boot token), dials the target through local Xray
// SOCKS5 (127.0.0.1:10808), performs a genuine BoringSSL/Chrome/Firefox/iOS
// TLS handshake via refraction-networking/utls, multiplexes HTTP/2 (or HTTP/1.1),
// and flushes streaming responses (e.g. Claude SSE) immediately.
package main

import (
	"bufio"
	"context"
	"crypto/subtle"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	utls "github.com/refraction-networking/utls"
	"golang.org/x/net/http2"
	"golang.org/x/net/proxy"
)

var hopHeaders = map[string]bool{
	"Connection":          true,
	"Keep-Alive":          true,
	"Proxy-Authenticate":  true,
	"Proxy-Authorization": true,
	"Te":                  true,
	"Trailers":            true,
	"Transfer-Encoding":   true,
	"Upgrade":             true,
}

type relay struct {
	socksAddr string
	defaultFP string
	token     []byte
	h2Trans   *http2.Transport

	mu     sync.Mutex
	h2Pool map[string]*http2.ClientConn
}

func selectHelloID(fp string) utls.ClientHelloID {
	switch strings.ToLower(strings.TrimSpace(fp)) {
	case "firefox":
		return utls.HelloFirefox_Auto
	case "ios", "safari":
		return utls.HelloIOS_Auto
	case "randomized", "random":
		return utls.HelloRandomizedALPN
	default:
		return utls.HelloChrome_Auto
	}
}

func rejectLocalIP(host string) error {
	ip := net.ParseIP(host)
	if ip == nil {
		return nil
	}
	if ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() || ip.IsUnspecified() || ip.IsMulticast() {
		return fmt.Errorf("refusing non-public target IP %s", host)
	}
	return nil
}

func (r *relay) getCachedH2(key string) *http2.ClientConn {
	r.mu.Lock()
	defer r.mu.Unlock()
	cc, ok := r.h2Pool[key]
	if !ok {
		return nil
	}
	if cc.CanTakeNewRequest() {
		return cc
	}
	delete(r.h2Pool, key)
	return nil
}

func (r *relay) putCachedH2(key string, cc *http2.ClientConn) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.h2Pool[key] = cc
}

func (r *relay) dialUTLS(ctx context.Context, host, port, fp string) (*utls.UConn, string, error) {
	dialer, err := proxy.SOCKS5("tcp", r.socksAddr, nil, proxy.Direct)
	if err != nil {
		return nil, "", fmt.Errorf("socks5 init: %w", err)
	}

	addr := net.JoinHostPort(host, port)
	var rawConn net.Conn
	if ctxDialer, ok := dialer.(proxy.ContextDialer); ok {
		rawConn, err = ctxDialer.DialContext(ctx, "tcp", addr)
	} else {
		rawConn, err = dialer.Dial("tcp", addr)
	}
	if err != nil {
		return nil, "", fmt.Errorf("socks5 dial %s: %w", addr, err)
	}

	tlsCfg := &utls.Config{
		ServerName:         host,
		InsecureSkipVerify: false,
	}
	uconn := utls.UClient(rawConn, tlsCfg, selectHelloID(fp))
	if err := uconn.HandshakeContext(ctx); err != nil {
		_ = rawConn.Close()
		return nil, "", fmt.Errorf("utls handshake %s: %w", addr, err)
	}
	return uconn, uconn.ConnectionState().NegotiatedProtocol, nil
}

func (r *relay) roundTrip(ctx context.Context, outReq *http.Request, host, port, fp string) (*http.Response, string, io.Closer, error) {
	poolKey := host + ":" + port + "|" + fp
	if cc := r.getCachedH2(poolKey); cc != nil {
		resp, err := cc.RoundTrip(outReq)
		if err == nil {
			return resp, "h2", nil, nil
		}
	}

	dialCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()

	uconn, alpn, err := r.dialUTLS(dialCtx, host, port, fp)
	if err != nil {
		return nil, "", nil, err
	}

	if alpn == "h2" {
		cc, err := r.h2Trans.NewClientConn(uconn)
		if err != nil {
			_ = uconn.Close()
			return nil, "", nil, fmt.Errorf("h2 client conn: %w", err)
		}
		r.putCachedH2(poolKey, cc)
		resp, err := cc.RoundTrip(outReq)
		if err != nil {
			return nil, "", nil, err
		}
		return resp, "h2", nil, nil
	}

	// HTTP/1.1 fallback over uTLS connection
	outReq.Proto = "HTTP/1.1"
	outReq.ProtoMajor = 1
	outReq.ProtoMinor = 1
	outReq.Close = true
	if err := outReq.Write(uconn); err != nil {
		_ = uconn.Close()
		return nil, "", nil, fmt.Errorf("h1 write: %w", err)
	}
	resp, err := http.ReadResponse(bufio.NewReader(uconn), outReq)
	if err != nil {
		_ = uconn.Close()
		return nil, "", nil, fmt.Errorf("h1 read: %w", err)
	}
	if alpn == "" {
		alpn = "http/1.1"
	}
	return resp, alpn, uconn, nil
}

func (r *relay) ServeHTTP(w http.ResponseWriter, req *http.Request) {
	gotTok := req.Header.Get("X-Fclaude-Relay-Token")
	if len(r.token) > 0 && subtle.ConstantTimeCompare([]byte(gotTok), r.token) != 1 {
		http.Error(w, "forbidden", http.StatusForbidden)
		return
	}

	targetHost := strings.TrimSpace(req.Header.Get("X-Fclaude-Target-Host"))
	targetPort := strings.TrimSpace(req.Header.Get("X-Fclaude-Target-Port"))
	fp := strings.TrimSpace(req.Header.Get("X-Fclaude-Fingerprint"))
	if targetPort == "" {
		targetPort = "443"
	}
	if fp == "" {
		fp = r.defaultFP
	}
	if targetHost == "" {
		http.Error(w, "missing target host", http.StatusBadRequest)
		return
	}
	if err := rejectLocalIP(targetHost); err != nil {
		http.Error(w, err.Error(), http.StatusForbidden)
		return
	}

	outURL := *req.URL
	outURL.Scheme = "https"
	if targetPort == "443" {
		outURL.Host = targetHost
	} else {
		outURL.Host = net.JoinHostPort(targetHost, targetPort)
	}

	outReq, err := http.NewRequestWithContext(req.Context(), req.Method, outURL.String(), req.Body)
	if err != nil {
		http.Error(w, "bad request", http.StatusBadRequest)
		return
	}
	outReq.Host = outURL.Host
	outReq.ContentLength = req.ContentLength

	for k, vv := range req.Header {
		if strings.HasPrefix(strings.ToLower(k), "x-fclaude-") || hopHeaders[http.CanonicalHeaderKey(k)] {
			continue
		}
		for _, v := range vv {
			outReq.Header.Add(k, v)
		}
	}

	resp, alpn, closer, err := r.roundTrip(req.Context(), outReq, targetHost, targetPort, fp)
	if err != nil {
		http.Error(w, "upstream utls error", http.StatusBadGateway)
		return
	}
	defer resp.Body.Close()
	if closer != nil {
		defer closer.Close()
	}

	for k, vv := range resp.Header {
		if hopHeaders[http.CanonicalHeaderKey(k)] {
			continue
		}
		for _, v := range vv {
			w.Header().Add(k, v)
		}
	}
	w.Header().Set("X-Fclaude-Upstream-Proto", resp.Proto)
	w.Header().Set("X-Fclaude-Upstream-Alpn", alpn)
	w.WriteHeader(resp.StatusCode)

	flusher, canFlush := w.(http.Flusher)
	buf := make([]byte, 16384)
	for {
		n, readErr := resp.Body.Read(buf)
		if n > 0 {
			if _, writeErr := w.Write(buf[:n]); writeErr != nil {
				return
			}
			if canFlush {
				flusher.Flush()
			}
		}
		if readErr != nil {
			return
		}
	}
}

func main() {
	listenAddr := flag.String("listen", "127.0.0.1:18080", "Loopback listen address")
	socksAddr := flag.String("socks", "127.0.0.1:10808", "Local Xray SOCKS5 address")
	defaultFP := flag.String("fp", "chrome", "Default uTLS ClientHello fingerprint")
	tokenFile := flag.String("token-file", "/run/fclaude/utls.token", "Shared loopback auth token file")
	flag.Parse()

	var tok []byte
	if *tokenFile != "" {
		raw, err := os.ReadFile(*tokenFile)
		if err != nil {
			log.Fatalf("[utls-relay] failed to read token file %s: %v", *tokenFile, err)
		}
		tok = []byte(strings.TrimSpace(string(raw)))
	}

	r := &relay{
		socksAddr: *socksAddr,
		defaultFP: *defaultFP,
		token:     tok,
		h2Trans:   &http2.Transport{},
		h2Pool:    make(map[string]*http2.ClientConn),
	}

	srv := &http.Server{
		Addr:              *listenAddr,
		Handler:           r,
		ReadHeaderTimeout: 15 * time.Second,
	}
	log.Printf("[utls-relay] Listening on %s -> socks5://%s (default_fp=%s)", *listenAddr, *socksAddr, *defaultFP)
	if err := srv.ListenAndServe(); err != nil {
		log.Fatalf("[utls-relay] server error: %v", err)
	}
}
