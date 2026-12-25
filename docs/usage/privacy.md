# Prove your code stays local

**The code you review never leaves the machine that reviews it.** You don't have to trust that
claim. This page shows how to test it, and what enforces it.

## One command

From a checkout of this repository:

```bash
docker compose run --rm dev build             # reviewer image
docker compose run --rm dev runtime           # runtime with the model baked in (downloads once, here)
docker compose run --rm dev prove-offline
# or the published images:
docker compose run --rm dev prove-offline --image munafsheikh/ai-code-reviewers:0.14.0 \
  --runtime-image munafsheikh/ai-code-reviewers-runtime:0.14.0
```

[This script](https://github.com/munafsheikh/ai-code-reviewers/blob/main/infrastructure/scripts/prove-offline.sh)
creates a Docker network that has no route to the internet, and puts the model on it. Then it:

1. checks that the network is isolated and that the model is on no other network;
2. tries to reach the internet **from inside both containers**, and expects every attempt to fail;
3. reviews a change **with the model** on that network;
4. reviews it again with rules only, in a container with no network at all.

```text
1. Isolated network
  PASS  network acr-proof-10481 is internal (no gateway, no route to the internet)
  PASS  runtime is attached to acr-proof-10481 only
2. No way out (probes from inside the containers)
  PASS  reviewer container: TCP to 1.1.1.1:443 and 8.8.8.8:53 refused, DNS for github.com and ollama.com fails
  PASS  runtime container: TCP to 1.1.1.1:443 refused
3. The review still works, with the model, inside the isolated network
  PASS  reviewed 1 file(s) with model qwen2.5-coder:1.5b (1 call(s)), gate: block
4. Rules-only review with no network interface at all (--network none)
  PASS  offline review completed with --network none
RESULT: PASS - the code under review could not leave this machine.
```

The review worked without a route to the internet, so it did not need one and could not have used one.

## What enforces it

There are several layers. If one fails, the others still hold.

| Layer | Mechanism | Check it |
|---|---|---|
| Network | Reviewer and model share a Docker `--internal` network (`backend` in Compose) | `docker network inspect <net> -f '{{.Internal}}'` prints `true` |
| No model download | The model is built into the runtime image | Run `docker run -d --name rt --network none <runtime>`, then `docker exec rt ollama list` shows the model |
| No calls home | `OLLAMA_NO_CLOUD=1` stops Ollama from contacting `ollama.com` | `docker logs <runtime>` shows no outbound attempts |
| Allowed hosts | The reviewer may contact only loopback, `llm-runtime`, `fake-runtime` and hosts in `ACR_ALLOWED_HOSTS`. Anything else fails before a connection opens | [`orchestrator/engine/http.py`](https://github.com/munafsheikh/ai-code-reviewers/blob/main/orchestrator/engine/http.py) |
| No proxy | `HTTP(S)_PROXY` is ignored unless you set `ACR_ALLOW_PROXY=1` | `_opener()` in the same file |
| No third-party code | The reviewer uses only the Python standard library, and pip is removed | `docker run --rm --entrypoint python <reviewer> -m pip` fails |
| Declared permissions | Every wrapper declares its network use, and `acr validate` checks the code against it | `wrappers/*/wrapper.toml` |
| Few privileges | Containers are read-only, run as uid 10001 and drop all capabilities | `docker inspect` (`ReadonlyRootfs`, `User`, `CapDrop`) |

## Check it by hand

### Rules only, with no network

This is the strongest form. The container can only talk to itself.

```bash
git diff main... | docker run --rm -i --read-only --network none munafsheikh/ai-code-reviewers:0.14.0 review --profile offline
```

### With the model, on an isolated network

[Step 3 of Getting started](getting-started.md#step-3-add-the-local-model) already works this way.
To watch the traffic, run this during a review. It prints any connection to an address outside
your private networks, so it should stay silent:

```bash
br=br-$(docker network inspect acr -f '{{.Id}}' | cut -c1-12)
sudo tcpdump -ni "$br" 'not (net 172.16.0.0/12 or net 10.0.0.0/8 or net 192.168.0.0/16)'   # stays silent
```

### In the report

Every review records what it used:

| Field | What it holds |
|---|---|
| `run.models` | Model id, name and digest |
| `run.calls` | Number of model calls |
| `run.routing` | Which model each skill used |
| `run.instructions` | Names and hashes of team instructions |
| `run.infrastructure_errors` | Problems reaching the model |

If the model cannot be reached, the report says `degraded`. It never switches to a hosted model:
the code to do that does not exist.

## The one network step: getting the images

Only two steps use the network: pulling the images, and building the runtime, which downloads the
model. Neither touches your code.

If the machine has no internet, [copy the images across](getting-started.md#step-1-pull-the-images-the-only-step-that-needs-a-network).
To check that an image is genuine, verify its signature:

```bash
cosign verify ghcr.io/munafsheikh/ai-code-reviewers@<digest> \
  --certificate-identity-regexp '^https://github.com/munafsheikh/ai-code-reviewers/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## What is not covered

- **CI runners you do not own.** On a GitHub-hosted runner, your code is already on GitHub's
  machine. The reviewer sends it nowhere else, but the machine is not yours. Use a self-hosted
  runner if that matters.
- **Your own settings.** You can widen the boundary by adding a remote host to
  `ACR_ALLOWED_HOSTS`, by setting `ACR_ALLOW_PROXY=1`, or by using a network that is not internal.
  `prove-offline` fails if the model is on any other network.
- **The HTTP service.** The reviewer needs a normal network to publish its port. The list of
  allowed hosts still applies, and the model stays on the internal network.
