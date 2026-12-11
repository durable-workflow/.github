FROM golang:1.27.4@sha256:6c84d962396dfb090cedb41e7ec9e9f979888641bb159a317a2bcb11c4f99bd5 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY activity_recovery.go ./main.go
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /activity-recovery-worker .

FROM scratch
COPY --from=build /activity-recovery-worker /activity-recovery-worker
USER 65534:65534
ENTRYPOINT ["/activity-recovery-worker"]
