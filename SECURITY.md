# Security Policy

Conpot is a honeypot. It is designed to be attacked, and every protocol handler
talks to untrusted, often hostile, clients. A flaw in Conpot can therefore hurt
the people who deploy it. We take reports seriously and appreciate responsible
disclosure.

## Supported versions

Security fixes are made on the `main` branch and shipped in the next release.
Older releases do not receive backports.

| Version                 | Supported |
| ----------------------- | --------- |
| `main` / latest release | Yes       |
| Older releases          | No        |

If you run an older version, please reproduce the issue on `main` before
reporting.

## Reporting a vulnerability

**Do not open a public GitHub issue, pull request or discussion for a
security problem.**

Report it privately through GitHub:

1. Go to the [Security tab](https://github.com/mushorg/conpot/security) of the
   repository.
2. Click **Report a vulnerability** to open a private security advisory.

Please include:

- The affected component (protocol, emulator, core module, template, Docker
  image, ...) and the Conpot version or commit.
- A description of the issue and its impact.
- Steps to reproduce: a packet capture, a script, or a minimal client is ideal.
- The template and configuration used, if they are relevant.
- Any suggested fix or mitigation.

Do not include real credentials, captured attacker data containing third-party
personal information, or data from live industrial systems in your report.

## What to expect

- We aim to acknowledge your report within **7 days**.
- We will confirm whether the issue is in scope and keep you informed while
  we work on a fix.
- When a fix is ready, we will publish it together with a GitHub Security
  Advisory and, where appropriate, request a CVE.
- We are happy to credit you in the advisory unless you prefer to stay
  anonymous.

Conpot is maintained by volunteers, so response times can vary. Please give us
a reasonable amount of time (normally up to 90 days) to fix the issue before
public disclosure.

## Scope

### In scope

Issues that let a remote client do more than talk to an emulated device, for
example:

- Code execution, memory exhaustion, or file system access on the host through
  a protocol handler, emulator, or the virtual file system (VFS).
- Escape from the VFS sandbox, or bypass of the privilege drop that Conpot
  performs when it starts as root.
- Denial of service that a single unauthenticated client can trigger cheaply,
  such as unbounded reads, missing socket timeouts, or allocations controlled
  by the attacker that stall or crash the honeypot.
- Abuse of Conpot as a relay or amplifier towards third parties (for example
  FTP bounce, open proxying, or UDP reflection with a large amplification
  factor).
- Proxy mode flaws that expose the real backend to more than the configured
  traffic.
- Log or output sink issues (JSON, SQLite, syslog, hpfeeds, ...) that let an
  attacker inject into, corrupt, or exfiltrate collected data, or that leak
  secrets from the deployment.
- Insecure defaults in the shipped templates, Dockerfile, or
  `docker-compose.yml`.

### Out of scope

- The fact that Conpot can be identified as a honeypot (fingerprinting).
  Better emulation fidelity is welcome as a normal issue or pull request.
- Emulated credentials, SNMP communities, SSL keys, and similar material in
  `conpot/templates/`. These are deception fixtures, not secrets.
- Weak or missing authentication in an emulated protocol, when the real
  device behaves the same way.
- Issues that need local access to the honeypot host or control over the
  configuration and templates.
- Vulnerabilities in third-party dependencies that do not affect Conpot. Please
  report those to the upstream project.
- Reports from automated scanners without a demonstrated impact.

## Deployment advice

Even without known bugs, run Conpot defensively:

- Run it in an isolated host, VM, or container with no route to production or
  operational technology (OT) networks.
- Do not run it as root. If it must bind low ports, let it drop privileges, or
  use port forwarding or container port mapping instead.
- Use proxy mode only with backends you are willing to expose to attackers.
- Keep Conpot and its dependencies up to date.
- Store collected logs securely. They contain attacker-supplied data.
