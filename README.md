# Agentic Context Service

A service that looks up company facts for your AI assistants and shows each one only what it is allowed to see.

[![CI](https://github.com/gainratio/agentic-context-service/actions/workflows/dagger.yml/badge.svg)](https://github.com/gainratio/agentic-context-service/actions/workflows/dagger.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**[Watch the walkthrough](https://open-source.gainratio.com/agentic-context-service/)** · **[How it works](docs/ARCHITECTURE.md)** · **[Use it in your own code](docs/ARCHITECTURE.md#use-it-in-your-own-code)**

Say your company has two AI assistants. One helps the pricing team. The other answers customers at
the help desk. Both look things up in company data, but the help desk one must never tell a
customer about an internal discount rule. And when one of them quotes a wrong price, you want to
know where it got the number.

With Agentic Context Service, both assistants ask in one place. The service checks who is asking
and sets aside everything that assistant may not see. Then it searches what is left and sends back
a few short passages. Each one says which record it came from and how old it is. You run the
service on your own machines.

![The demo page after the pricing assistant asks "What is the discount limit for NS-100?": four plain steps show the question, what the service did (checked the signature, blocked 4 of 7 records), the 3 facts sent back with their sources, and why it matters](docs/assets/live-demo.gif)

## Try it

You need `git`, `make`, and [uv](https://docs.astral.sh/uv/), which installs the right Python for
you. No API key and no Docker.

```bash
git clone https://github.com/gainratio/agentic-context-service.git
cd agentic-context-service
make demo
```

The first run downloads about 200 MB, so give it a minute or two. Then your browser opens
http://127.0.0.1:8090/demo/. Press Ctrl+C to stop it.

You get a made-up shoe shop. Ask for the discount limit as the pricing assistant, and you see the
20% rule and the record it came from. Ask again as the help desk assistant, and you get the
approved 15% sale instead. The page lists what was held back, and why. It is an offline demo:
nothing leaves your computer.

## When to use it

Use it when you have several assistants, rules about who may see what, and a need to trace every
answer back to a record.

If you have one assistant and one data source, let it query the source directly. If everyone may
read everything, a vector database is simpler. If you don't want to run anything, use a hosted
product.

## What it does not do

- It is Beta. Version 0.1.1 is the current tagged release and is not published to PyPI, so you
  install it from this repository. Skip the stale v0.1.0 tag, which uses packages with known
  security holes.
- It is not a chat app. It is the lookup your assistants call.
- It has no single sign-on. Each assistant gets a fixed secret token, or you
  [plug in your own login](docs/ARCHITECTURE.md#security-and-trust-model).
- It keeps a searchable copy of your data, so a change in your database shows up a moment later.
- The Docker setup is for trying it on a laptop, not for production.
- It can't protect you from someone who controls the server, or from what an AI company does with
  text you send it. Nothing leaves your machines unless you turn on the live AI mode.

## Learn more

- [How it works](docs/ARCHITECTURE.md): the API, the security model, and every setting. There is a
  [five-minute version](docs/architecture/README.md) and an
  [interactive map](docs/architecture/index.html).
- [Run the full version in Docker](docs/ARCHITECTURE.md#the-local-showcase).
- [Operations](docs/operations.md), [backup and recovery](docs/backup-recovery.md), and the
  [threat model](docs/threat-model/README.md).
- [API contract](packages/contracts/openapi.yaml), [examples](examples/), and the
  [full specification](docs/specification.md).
- Measured speed: [offline](reports/performance.md) and [full version](reports/performance-stack.md).
- [Work on the code](docs/GETTING_STARTED.md), [contribute](CONTRIBUTING.md),
  [design decisions](docs/adr/), [changelog](CHANGELOG.md), and [roadmap](ROADMAP.md).
- [Report a security problem](SECURITY.md).

MIT licensed. See [LICENSE](LICENSE).
