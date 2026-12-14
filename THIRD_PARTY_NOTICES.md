# Third-party notices

SyncPulse Connector is licensed under the Elastic License 2.0 (see `LICENSE`). It uses
the third-party software below, each under its own licence. The container image
carries each Python package's own licence files in its `*.dist-info` folder.

Generated from the installed package metadata of the hashed lock files; a test keeps
this list equal to the locks and refuses an unreviewed copyleft or unknown licence.

## Bundled with the connector

| Component | Version | Licence | Where |
|---|---|---|---|
| htmx | 1.9.12 | BSD-2-Clause | `agent/ui/static/htmx.min.js` (vendored, unmodified) |
| tini | 0.19.0 | MIT | the container image's init process (`/usr/bin/tini`) |
| Python | 3.12.16 | PSF-2.0 | the container image's base (`python:3.12.16-slim-trixie`), with Debian packages under their own licences |

## Python packages

Use: **runtime** = installed in the connector image (`requirements.lock`); **build** =
only to build the wheel (`requirements-build.lock`); **test** = only to run the tests
(`requirements-dev.lock`).

| Package | Version | Licence | Use | Project |
|---|---|---|---|---|
| annotated-doc | 0.0.4 | MIT | runtime, test | https://github.com/fastapi/annotated-doc |
| annotated-types | 0.7.0 | MIT | runtime, test | https://github.com/annotated-types/annotated-types |
| anyio | 4.13.0 | MIT | runtime, test | https://github.com/agronholm/anyio |
| certifi | 2026.5.20 | MPL-2.0 | runtime, test | https://github.com/certifi/python-certifi |
| cffi | 2.0.0 | MIT | runtime, test | https://github.com/python-cffi/cffi |
| charset-normalizer | 3.4.7 | MIT | runtime, test |  |
| click | 8.4.1 | BSD-3-Clause | runtime, test | https://github.com/pallets/click/ |
| cryptography | 48.0.0 | Apache-2.0 OR BSD-3-Clause | runtime, test | https://github.com/pyca/cryptography |
| fastapi | 0.137.1 | MIT | runtime, test | https://github.com/fastapi/fastapi |
| google-ads | 31.0.0 | Apache-2.0 | runtime, test | https://github.com/googleads/google-ads-python |
| google-api-core | 2.31.0 | Apache-2.0 | runtime, test | https://github.com/googleapis/google-cloud-python/tree/main/packages/google-api-core |
| google-auth | 2.55.0 | Apache-2.0 | runtime, test | https://github.com/googleapis/google-cloud-python/tree/main/packages/google-auth |
| google-auth-oauthlib | 1.4.0 | Apache-2.0 | runtime, test | https://github.com/googleapis/google-cloud-python/tree/main/packages/google-auth-oauthlib |
| googleapis-common-protos | 1.75.0 | Apache-2.0 | runtime, test | https://github.com/googleapis/google-cloud-python/tree/main/packages/googleapis-common-protos |
| grpcio | 1.81.1 | Apache-2.0 | runtime, test | https://grpc.io |
| grpcio-status | 1.81.1 | Apache-2.0 | runtime, test | https://grpc.io |
| h11 | 0.16.0 | MIT | runtime, test | https://github.com/python-hyper/h11 |
| httpcore | 1.0.9 | BSD-3-Clause | runtime, test | https://www.encode.io/httpcore/ |
| httpx | 0.28.1 | BSD-3-Clause | runtime, test | https://github.com/encode/httpx |
| idna | 3.18 | BSD-3-Clause | runtime, test | https://github.com/kjd/idna |
| jinja2 | 3.1.6 | BSD-3-Clause | runtime, test | https://github.com/pallets/jinja/ |
| markupsafe | 3.0.3 | BSD-3-Clause | runtime, test | https://github.com/pallets/markupsafe/ |
| oauthlib | 3.3.1 | BSD-3-Clause | runtime, test | https://github.com/oauthlib/oauthlib |
| proto-plus | 1.28.0 | Apache-2.0 | runtime, test | https://github.com/googleapis/google-cloud-python |
| protobuf | 7.35.1 | BSD-3-Clause | runtime, test | https://developers.google.com/protocol-buffers/ |
| pyasn1 | 0.6.3 | BSD-2-Clause | runtime, test | https://github.com/pyasn1/pyasn1 |
| pyasn1-modules | 0.4.2 | BSD-2-Clause | runtime, test | https://github.com/pyasn1/pyasn1-modules |
| pycparser | 3.0 | BSD-3-Clause | runtime, test | https://github.com/eliben/pycparser |
| pydantic | 2.13.4 | MIT | runtime, test | https://github.com/pydantic/pydantic |
| pydantic-core | 2.46.4 | MIT | runtime, test | https://github.com/pydantic/pydantic |
| pydantic-settings | 2.14.1 | MIT | runtime, test | https://github.com/pydantic/pydantic-settings |
| python-dotenv | 1.2.2 | BSD-3-Clause | runtime, test | https://github.com/theskumar/python-dotenv |
| python-multipart | 0.0.32 | Apache-2.0 | runtime, test | https://github.com/Kludex/python-multipart |
| pyyaml | 6.0.3 | MIT | runtime, test | https://pyyaml.org/ |
| requests | 2.34.2 | Apache-2.0 | runtime, test | https://github.com/psf/requests |
| requests-oauthlib | 2.0.0 | ISC | runtime, test | https://github.com/requests/requests-oauthlib |
| starlette | 1.3.1 | BSD-3-Clause | runtime, test | https://github.com/Kludex/starlette |
| typing-extensions | 4.15.0 | PSF-2.0 | runtime, test | https://github.com/python/typing_extensions |
| typing-inspection | 0.4.2 | MIT | runtime, test | https://github.com/pydantic/typing-inspection |
| tzdata | 2026.2 | Apache-2.0 | runtime, test | https://github.com/python/tzdata |
| urllib3 | 2.7.0 | MIT | runtime, test |  |
| uvicorn | 0.49.0 | BSD-3-Clause | runtime, test | https://uvicorn.dev/ |
| websockets | 16.0 | BSD-3-Clause | runtime, test | https://github.com/python-websockets/websockets |
| hatchling | 1.33.0 | MIT | build | https://hatch.pypa.io/latest/ |
| packaging | 26.2 | Apache-2.0 OR BSD-2-Clause | build, test | https://github.com/pypa/packaging |
| pathspec | 1.1.1 | MPL-2.0 | build | https://github.com/cpburnz/python-pathspec |
| pluggy | 1.6.0 | MIT | build, test |  |
| tomlkit | 0.15.3 | MIT | build | https://github.com/python-poetry/tomlkit |
| trove-classifiers | 2026.9.21.13 | Apache-2.0 | build | https://github.com/pypa/trove-classifiers |
| iniconfig | 2.3.0 | MIT | test | https://github.com/pytest-dev/iniconfig |
| pygments | 2.20.0 | BSD-2-Clause | test | https://pygments.org |
| pytest | 9.0.3 | MIT | test | https://docs.pytest.org/en/latest/ |
| pytest-asyncio | 1.4.0 | Apache-2.0 | test | https://github.com/pytest-dev/pytest-asyncio |
| ruff | 0.15.16 | MIT | test | https://docs.astral.sh/ruff |
