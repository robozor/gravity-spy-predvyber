FROM alpine:3.15

RUN apk add --update --upgrade postgresql-client

COPY Scripts /usr/local/src/scripts
WORKDIR /usr/local/src/scripts

ENTRYPOINT ["sh", "-c"]