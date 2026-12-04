# Vendored front-end libraries

These files are served from this app, not from a CDN, so every page works on a
venue network with no internet access (TVs, iPads and phones only need to reach
the laptop or server). Templates load them with `asset_url('vendor/...')`.

Do not edit them. To upgrade one, download the new version from the same place,
replace the file(s), update the table and run the tests
(`tests/test_qa3_k4.py` fails if any page loads a script, stylesheet or font
from another host).

| File(s) | Library and version | Downloaded from | Licence |
|---|---|---|---|
| `bootstrap/bootstrap.min.css` | Bootstrap 5.3.2 | https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css | MIT |
| `bootstrap/bootstrap.bundle.min.js` | Bootstrap 5.3.2 (with Popper) | https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js | MIT |
| `bootstrap-icons/bootstrap-icons.css` | Bootstrap Icons 1.11.1 | https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.1/font/bootstrap-icons.css | MIT |
| `bootstrap-icons/fonts/bootstrap-icons.woff2`, `.woff` | Bootstrap Icons 1.11.1 | https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.1/font/fonts/ | MIT |
| `socket.io/socket.io.min.js` | Socket.IO client 4.7.2 (works with python-socketio 5.10 / Flask-SocketIO 5.3.6) | https://cdn.socket.io/4.7.2/socket.io.min.js | MIT |
| `jsqr/jsQR.min.js` | jsQR 1.4.0 (QR scanner on the iPad's "Scan TV code") | https://cdn.jsdelivr.net/npm/jsqr@1.4.0/dist/jsQR.min.js | Apache-2.0 |

The only change to the downloaded files: the trailing `sourceMappingURL`
comment was removed (the `.map` files are not vendored). The icon CSS loads its
fonts from `./fonts/`, so keep that folder next to it.

The registration and TV pairing QR codes are drawn on the server (Python
`qrcode` package), so they need no internet either.
