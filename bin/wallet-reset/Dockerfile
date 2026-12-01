# Build on the deployment host: docker build -t new-api-wallet-gate:2 bin/wallet-reset
FROM redis:7-alpine@sha256:ff02b58f971e7d7d156a1267e283fcbbeee91773b6aa36c49dac28ecfe28eadf

RUN apk add --no-cache nftables=1.1.1-r0 iproute2-ss=6.11.0-r0

ENTRYPOINT ["/usr/sbin/nft"]
