FROM prism-tools:06a1e61b37a2
USER root
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends locales \
    && localedef -i zh_TW -f UTF-8 zh_TW.UTF-8 && rm -rf /var/lib/apt/lists/*
# Programs that ignore TZ or start with a clean environment read these files.
RUN sed -i -E 's/^# *(zh_TW\.UTF-8 UTF-8)$/\1/' /etc/locale.gen \
    && grep -qxF 'zh_TW.UTF-8 UTF-8' /etc/locale.gen \
    && printf 'LANG=zh_TW.UTF-8\n' >/etc/locale.conf \
    && printf 'Asia/Taipei\n' >/etc/timezone \
    && ln -snf /usr/share/zoneinfo/Asia/Taipei /etc/localtime
ENV TZ=Asia/Taipei LANG=zh_TW.UTF-8 LC_ALL=zh_TW.UTF-8
USER node
