/* Minimal PID 1 init reaper for fclaude sandbox.
 * Replaces `sleep infinity` so /proc/1/comm and /proc/1/cmdline appear as standard `/sbin/init`
 * while cleanly reaping zombie children and handling SIGTERM/SIGINT.
 */
#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>

static volatile sig_atomic_t running = 1;

static void handle_term(int sig) {
    (void)sig;
    running = 0;
}

static void handle_chld(int sig) {
    (void)sig;
    while (waitpid(-1, NULL, WNOHANG) > 0) {
    }
}

int main(void) {
    struct sigaction sa_term = {0};
    sa_term.sa_handler = handle_term;
    sigaction(SIGTERM, &sa_term, NULL);
    sigaction(SIGINT, &sa_term, NULL);

    struct sigaction sa_chld = {0};
    sa_chld.sa_handler = handle_chld;
    sa_chld.sa_flags = SA_RESTART | SA_NOCLDSTOP;
    sigaction(SIGCHLD, &sa_chld, NULL);

    while (running) {
        pause();
    }
    return 0;
}
