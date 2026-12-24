# Go SDK decoder for the codec differential harness. go.sum pins the
# published module.
FROM golang:1.27.4@sha256:6c84d962396dfb090cedb41e7ec9e9f979888641bb159a317a2bcb11c4f99bd5 AS build
WORKDIR /src
COPY go.mod go.sum ./
COPY sdk-go ./sdk-go
# A shared builder can cap build parallelism, for example with GOFLAGS=-p=4.
ARG GOFLAGS
RUN go mod download
COPY main.go ./
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /decode .

FROM scratch
COPY --from=build /decode /decode
USER 65534:65534
ENTRYPOINT ["/decode"]
