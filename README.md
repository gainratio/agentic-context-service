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

![The demo page. The pricing assistant asks for a discount limit and gets the 20% rule, with its source. The help desk assistant asks the same and gets the 15% sale. What was held back is listed.](docs/assets/live-demo.gif)

## Try it

You need `git`, `make`, and [uv](https://docs.astral.sh/uv/), which installs the right Python for
you. No API key and no Docker.

```bash
git clone https://github.com/gainratio/agentic-context-service.git
cd agentic-context-service
make demo
```

The first run downloads about 85 MB. Then your browser opens
http://127.0.0.1:8090/demo/. Press Ctrl+C to stop.

You get a made-up shoe shop. Ask for the discount limit as the pricing assistant, and you see the
20% rule and the record it came from. Ask again as the help desk assistant, and you get the
approved 15% sale instead. The page lists what was held back, and why. It is an offline demo:
nothing leaves your computer.

To use your own records, run the [full version](docs/ARCHITECTURE.md#the-local-showcase) in Docker
and [follow this guide](docs/ARCHITECTURE.md#use-your-own-data):

1. Your records go in a PostgreSQL table, one row each.
2. Each row says which jobs may see it, such as `customer-support`. One file holds the other rules.
3. Each assistant gets its own token and asks with
   [one web request](docs/ARCHITECTURE.md#use-it-in-your-own-code).

## When to use it

Use it when you have several assistants, rules about who may see what, and a need to know where
each answer came from.

If you have one assistant and one data source, let it query the source directly. If everyone may
read everything, a vector database is simpler. If you don't want to run anything, use a hosted
product.

## What it does not do

- It is Beta, and not on PyPI. Install the current version from this repository.
- It copies from PostgreSQL only, and only from tables with
  [these nine columns](docs/ARCHITECTURE.md#use-your-own-data). For anything else, you write the
  import.
- It is not a chat app. It is the lookup your assistants call.
- It has no single sign-on. Each assistant gets a fixed secret token, or you
  [plug in your own login](docs/ARCHITECTURE.md#security-and-trust-model).
- It searches its own copy of your data. New and changed rows show up there a moment later.
- The Docker setup is for trying it on a laptop, not for production.
- It sends nothing outside your machines
  [by default](docs/ARCHITECTURE.md#what-leaves-your-machines). But if your assistant runs on an AI
  company's model, that company sees what your assistant gets.
- It can't protect you from someone who controls the server.

## Learn more

- [How it works in five minutes](docs/architecture/README.md)
- [The details](docs/ARCHITECTURE.md): API, security, and settings
- [Keep it running](docs/operations.md)
- [Work on the code](docs/GETTING_STARTED.md)
- [Report a security problem](SECURITY.md)
- [All the docs](docs/ARCHITECTURE.md#all-the-docs)

MIT licensed. See [LICENSE](LICENSE).
