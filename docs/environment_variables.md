# Environment Variables

The HTTPX library can be configured via environment variables.
Environment variables are used by default. To ignore environment variables, `trust_env` has to be set `False`. There are two ways to set `trust_env` to disable environment variables:

* On the client via `httpx.Client(trust_env=False)`.
* Using the top-level API, such as `httpx.get("<url>", trust_env=False)`.

Here is a list of environment variables that HTTPX recognizes and what function they serve:

## Proxies

The environment variables documented below are used as a convention by various HTTP tooling, including:

* [cURL](https://github.com/curl/curl/blob/master/docs/MANUAL.md#environment-variables)
* [requests](https://github.com/psf/requests/blob/master/docs/user/advanced.rst#proxies)

For more information on using proxies in HTTPX, see [HTTP Proxying](advanced/proxies.md#http-proxying).

### `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`

Valid values: A URL to a proxy

`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` set the proxy to be used for `http`, `https`, or all requests respectively.

The variable names are matched case-insensitively, so `HTTP_PROXY`,
`http_proxy` and `Http_Proxy` are all recognized. If both the uppercase and
lowercase spellings are set, the lowercase variable takes precedence.

When more than one proxy variable applies, the most specific match wins:
a scheme-specific `HTTP_PROXY`/`HTTPS_PROXY` takes precedence over
`ALL_PROXY`.

```bash
export HTTP_PROXY=http://my-external-proxy.com:1234

# This request will be sent through the proxy
python -c "import httpx; httpx.get('http://example.com')"

# This request will be sent directly, as we set `trust_env=False`
python -c "import httpx; httpx.get('http://example.com', trust_env=False)"

```

### `NO_PROXY`

Valid values: a comma-separated list of hostnames/urls

`NO_PROXY` disables the proxy for specific urls

Entries are matched case-insensitively and may take any of the following
forms:

* A domain name, such as `example.com`, matches the domain and any of its
  subdomains (`www.example.com`). Prefix the name with a dot, or use an
  explicit wildcard, to match subdomains only: `.example.com` and
  `*.example.com` match `www.example.com` but not `example.com`.
* A hostname or domain with an explicit port, such as `example.com:8080`
  or `localhost:3000`, only matches requests on that port.
* An IPv4 or IPv6 address, such as `127.0.0.1` or `::1`. An IPv6 literal
  with a port must be enclosed in square brackets, as in `[::1]:8080`.
* An IP network in CIDR notation, such as `192.168.0.0/16` or
  `2001:db8::/32`, matches any address inside the network.
* A full URL including a scheme, such as `http://example.com`, only
  matches that scheme.
* The wildcard `*` disables proxies for every request.

Entries that cannot be parsed are ignored, so a single malformed
`NO_PROXY` value does not prevent the remaining entries from working.

An explicitly configured proxy (the `proxy=` argument or a custom
`mounts=` entry) always takes precedence over the proxy environment
variables and `NO_PROXY`.

```bash
export HTTP_PROXY=http://my-external-proxy.com:1234
export NO_PROXY=http://127.0.0.1,python-httpx.org

# As in the previous example, this request will be sent through the proxy
python -c "import httpx; httpx.get('http://example.com')"

# These requests will be sent directly, bypassing the proxy
python -c "import httpx; httpx.get('http://127.0.0.1:5000/my-api')"
python -c "import httpx; httpx.get('https://www.python-httpx.org')"
```

## `SSL_CERT_FILE`

Valid values: a filename

If this environment variable is set then HTTPX will load
CA certificate from the specified file instead of the default
location.

Example:

```console
SSL_CERT_FILE=/path/to/ca-certs/ca-bundle.crt python -c "import httpx; httpx.get('https://example.com')"
```

## `SSL_CERT_DIR`

Valid values: a directory following an [OpenSSL specific layout](https://www.openssl.org/docs/manmaster/man3/SSL_CTX_load_verify_locations.html).

If this environment variable is set and the directory follows an [OpenSSL specific layout](https://www.openssl.org/docs/manmaster/man3/SSL_CTX_load_verify_locations.html) (ie. you ran `c_rehash`) then HTTPX will load CA certificates from this directory instead of the default location.

Example:

```console
SSL_CERT_DIR=/path/to/ca-certs/ python -c "import httpx; httpx.get('https://example.com')"
```
