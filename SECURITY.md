# Security policy

## Report a vulnerability privately

Email the maintainer at **changwu_li@hust.edu.cn** with the affected commit or
version, impact and a minimal reproduction using synthetic data. If GitHub's
private vulnerability reporting is available, you may also use **Security →
Report a vulnerability** in this repository. Coordinate disclosure privately
before publishing details.

Never post API keys, access tokens, passwords, private keys, credential files or
unredacted logs in public issues or pull requests. If a credential is exposed,
revoke or rotate it immediately and report the exposure privately; deleting the
public text does not invalidate the credential.

## Validation boundary

The default test suite, operator examples and `sage-daily demo` use offline
fixtures and synthetic or mocked model responses. They do not verify live model
providers, external APIs, deployment security or production credentials. Live
checks require explicit opt-in and separate credentials. Keep secrets in the
process environment or private local configuration, and redact shared artifacts.
