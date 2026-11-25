# claude 는 공식 npm 꾸러미로 설치한다. 설치가 고르는 것은 플랫폼별 단일 실행 파일이라 그 파일만 옮긴다(실행에 node 가 없어도 된다).
# 판은 고정한다 — 도구 없음의 방어는 이 판으로 실제 claude 에서 잰 것이다. 바꾸면 README 의 "도구 없음" 절에 적은 대로 다시 잰다.
FROM node:22-bookworm-slim AS claude-install
ARG CLAUDE_CODE_VERSION=2.1.331
RUN npm install --global "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" && npm cache clean --force

FROM python:3.12-slim AS base
WORKDIR /app
COPY runner ./runner

# 테스트 — 배포 전에 ci-cd agent 가 `docker build --target test` 로 실행한다 (실패하면 배포 안 함). 실제 claude 대신 가짜를 쓴다.
FROM base AS test
COPY tests ./tests
# 저장소의 틀을 보는 테스트(RepositoryLayoutTest)가 이 세 파일을 읽는다
COPY Dockerfile .env.example docker-compose.yml ./
RUN python -m unittest

FROM base
COPY --from=claude-install /usr/local/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude
# 장부 폴더 /data 는 이 사용자의 것 — 이름 있는 볼륨은 처음 붙을 때 이 소유를 물려받는다
RUN useradd --create-home --uid 10001 runner && mkdir /data && chown runner:runner /data
USER runner
EXPOSE 15200
CMD ["python", "-m", "runner"]
