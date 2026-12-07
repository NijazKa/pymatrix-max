Synthetic CA and server certificate/key for offline loopback tests only.
The server certificate covers fd2.oneme.ru and localhost, but is signed solely
by the test CA. It is not a production certificate or private key.
Tests resolve these names to a local 127.0.0.1 test server; no real MAX is used.
