<!--
SPDX-FileCopyrightText: 2021-2026 Alliander N.V.

SPDX-License-Identifier: MPL-2.0
-->

# Deployment configuration

Expiration checking is enabled by default. To override this per deployment, set the
`ENABLE_EXPIRATION_CHECKING` environment variable to `false`:

```bash
ENABLE_EXPIRATION_CHECKING=false
```

When enabled, API version and project expiration dates are read from
`weather_provider_api/config/api-config.toml`. Disabling the check bypasses expiration
validation for that deployment; it does not change those dates.

## CORS

CORS is disabled by default. To enable it, configure explicit origins before starting the API:

```bash
ENABLE_CORS_HANDLING=true
CORS_ALLOW_ORIGINS='["https://weather.example.com"]'
```

By default, only `GET` requests and the `Accept` header are allowed, and credentials are disabled.
Deployments that need additional methods, headers, or credentials can set `CORS_ALLOW_METHODS`,
`CORS_ALLOW_HEADERS`, or `CORS_ALLOW_CREDENTIALS`. Enabling CORS without an allowed origin or
origin regex is a configuration error. CORS does not replace API authentication.

## Reverse proxies

Forwarded client addresses are trusted only from loopback by default. Set `FORWARDED_ALLOW_IPS`
to the IP addresses or CIDR ranges of the actual reverse proxies, for example:

```bash
FORWARDED_ALLOW_IPS=10.20.0.0/16
```

Configure the proxy to overwrite incoming `X-Forwarded-For` headers with the client address.
Do not set `FORWARDED_ALLOW_IPS` to `*`; untrusted clients could then spoof their address and
evade IP-based rate limits.

## Gunicorn workers

The Gunicorn image defaults to one worker through `WEB_CONCURRENCY=1`. Override this environment
variable only after measuring memory use and request throughput in the target deployment.

## Container platform and base images

Published container images target `linux/amd64`. The Dockerfile pins the Python Debian slim base
and the build-only `uv` image by digest; it copies only the `uv` executables into the final image.
The Debian base is retained so ecCodes can be installed from its system packages.
