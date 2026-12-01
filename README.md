# CCode gateway

[README на русском](README.ru.md)

A local gateway to `api.ccode.si` in OpenAI format. It lets you spend CCode
credits from any tool that can set a custom base URL: DeepSeek Harness, Cursor,
Continue, your own script.

## Why it exists

CCode has two limitations, and the gateway removes both.

First: the free key is accepted only from a request that looks like their own
app. They tell it by one feature — the `User-Agent` header, which must start with
`Bun/` or `ccode/`. With any other header the server answers `403 plan_required`,
and on the model list it returns an empty list instead of an error. Not every
tool lets you set your own headers, so this gateway sits between the client and
their server: it adds the header once, and the client never has to think about
it.

Second: their model list returns every model twice, with the `-free` suffix and
without. On a free key those are the same models at the same price, and a choice
of twelve items only confuses. The gateway shows six free models under plain
names.

The key is never exposed: a client can talk to the gateway with its own local
token, and only the gateway knows the real key.

## Requirements

* Python 3.10 or newer. No third-party libraries, standard library only.
* A CCode key from app.ccode.si/keys. The free plan is enough.

Tested on 3.11 and 3.12.

## Quick start

1. Put the key into an environment variable.

macOS and Linux, for the current terminal session:

```bash
export CCODE_UPSTREAM_KEY="sk-lg-..."
```

To avoid repeating it, add that line to `~/.zshrc` (macOS) or `~/.bashrc`
(Linux) and open a new terminal.

Windows PowerShell, for the current session:

```powershell
$env:CCODE_UPSTREAM_KEY = "sk-lg-..."
```

To persist the value in your account:

```powershell
setx CCODE_UPSTREAM_KEY "sk-lg-..."
```

After `setx` a new terminal window already sees the value, while one started
before it does not — reopen it.

2. Start the gateway from the folder that holds the file:

```bash
python3 ccode_gateway.py
```

On Windows use `python ccode_gateway.py` (or `py -3 ccode_gateway.py`). You need
Python 3.10 or newer; check with `python3 --version`.

The window shows a line like:

```
09:07:00 listening on http://127.0.0.1:8788/v1  upstream=api.ccode.si  ua=Bun/1.4.2  token-check=off
```

Keep the window open for as long as you use the gateway. Close it and the
gateway stops.

3. Point your tool at it:

|Setting|Value|
|-|-|
|Base URL|`http://127.0.0.1:8788/v1`|
|API key|any string, e.g. `local` (when token checking is off)|
|Model|any from the list below|

## Autostart

Optional, so the gateway comes up by itself.

Linux, user unit `~/.config/systemd/user/ccode-gateway.service` (the key comes
from `%h/.config/ccode-gateway.env` so it stays out of the unit file):

```ini
[Unit]
Description=ccode gateway - openai-compatible front for api.ccode.si
After=network-online.target

[Service]
Type=simple
EnvironmentFile=%h/.config/ccode-gateway.env
ExecStart=/usr/bin/python3 %h/ccode-gateway/ccode_gateway.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now ccode-gateway
```

macOS, file `~/Library/LaunchAgents/dev.vlelyavin.ccode-gateway.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>dev.vlelyavin.ccode-gateway</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/Users/<you>/ccode-gateway/ccode_gateway.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>CCODE_UPSTREAM_KEY</key><string>sk-lg-...</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
```

```bash
launchctl load ~/Library/LaunchAgents/dev.vlelyavin.ccode-gateway.plist
```

Windows — a Startup shortcut running `python ccode_gateway.py`, or a Task
Scheduler job with an "at logon" trigger.

## Models

The gateway serves exactly these six, under plain names:

|Name|Price input / output per 1M tokens|Context|
|-|-|-|
|`deepseek-v4.1-flash`|$0.15 / $0.60|1M|
|`glm-5.3-flash`|$0.15 / $0.50|1M|
|`glm-5.3`|$1.40 / $4.40|1M|
|`qwen-4-max`|$1.50 / $4.50|1M|
|`qwen-3.8-max`|$2.00 / $6.00|1M|
|`kimi-k3.1-pro`|$2.00 / $10.00|1M|

Check the list live:

```bash
curl -sS http://127.0.0.1:8788/v1/models
```

For agent loops take `deepseek-v4.1-flash` or `glm-5.3-flash`: they are an order
of magnitude cheaper than the other four. Of those two, `deepseek-v4.1-flash` is
cheaper on output, `glm-5.3-flash` is nearly the same on cache reads. `glm-5.3`
is a reasonable middle ground; `kimi-k3.1-pro` is the most expensive — its output
costs 17 times more than `deepseek-v4.1-flash` output.

## Endpoints

|Method|Path|What it does|
|-|-|-|
|POST|`/v1/chat/completions`|model response, streaming and non-streaming|
|GET|`/v1/models`|the six free models|
|GET|`/healthz`|liveness check that never calls upstream|

Everything else gets a `404` from the gateway itself and never reaches upstream.
In particular there is no `/v1/messages` (the Anthropic format): the gateway
speaks OpenAI only, so Claude Code cannot connect to it — Claude Code talks
Anthropic exclusively.

The request body is accepted both with `Content-Length` and as
`Transfer-Encoding: chunked`. Bodies over 64 MB are rejected. If the body is
shorter than declared, the gateway answers
`400 request body ended before its declared length` instead of forwarding a
truncated request upstream.

Other methods (`PUT`, `DELETE`, `PATCH`, `OPTIONS`, `TRACE`) get a `405` in
OpenAI format rather than an HTML page. `HEAD /healthz` behaves like a normal
liveness check: `200` with no body.

A client that opens a connection and goes silent is dropped after 120 seconds:
a stuck harness does not hold the gateway's stream and memory forever.

## Settings

Everything goes through environment variables; nothing is stored in files.

|Variable|Required|Default|What it sets|
|-|-|-|-|
|`CCODE_UPSTREAM_KEY`|yes|—|the CCode key. Without it the gateway will not start; a key made of spaces does not count either|
|`CCODE_GATEWAY_TOKEN`|no|empty|when set, the client must send it as `Authorization: Bearer <token>` or `x-api-key`. Then the real key never goes into your tool. `/healthz` stays open|
|`CCODE_GATEWAY_PORT`|no|`8788`|port on `127.0.0.1`. Not a number or outside 1–65535 — startup fails|
|`CCODE_UPSTREAM_UA`|no|`Bun/1.4.2`|the header sent upstream. No need to change it; an empty value is replaced with the default, and the log prints what will actually be sent|

A busy port is a startup failure with a message, not a second "working"
instance: on Windows two processes can bind the same port by default, and then
requests land on one or the other at random.

Example with token checking, when a tool demands a key:

```bash
export CCODE_UPSTREAM_KEY="sk-lg-..."
export CCODE_GATEWAY_TOKEN="my-local-token"
python3 ccode_gateway.py
```

In the tool then: key `my-local-token`, address as usual.

## Troubleshooting

**`0 free models` in the log and an empty list.** The `User-Agent` that went
upstream is not one the server recognises. The startup line prints what will
actually be sent (`ua=...`), so compare against it. An empty value is replaced
with `Bun/1.4.2` on its own, so a manually set non-standard one is the likely
culprit.

**`403` on a request.** Same thing, but on a regular response rather than on the
list.

**`401` on everything except `/healthz`.** `CCODE_GATEWAY_TOKEN` is set and the
client sends a different key. Either drop the variable or put the right value
into the tool.

**`upstream-unreachable`.** No access to `api.ccode.si`: network, VPN or a block.

**`429`.** You hit their limit: 30 requests per minute and 4 concurrent. Wait as
many seconds as the `retry-after` header says.

**Port busy.** The log shows `cannot listen on 127.0.0.1:8788`. Set another port:
`CCODE_GATEWAY_PORT=8789 python3 ccode_gateway.py`.

**`400 request body must be a JSON object`.** The client sent a list, a string or
a number instead of an object. That is a client bug; the gateway answered
correctly.

**`400 chunked body ...`.** The client sent the body in chunks with broken
framing. Check the client.

## Key limits

Counted in money, not tokens. On the free plan: $5 per 5 hours, $10 per week,
$10 per month, 30 requests per minute, 4 concurrent. What is left shows up in
response headers like `x-ccode-limit-5h-remaining`.

## Risks

The gateway bypasses a plan restriction, not a technical fault: CCode states
plainly that the free plan works only inside their app, and their Acceptable Use
forbids circumventing plan limits. In practice the key can be revoked and the
account closed. This is a deliberate decision; the gateway only removes the
technical hassle — it does not make the usage permitted.

Worth knowing as well: their client checks in with their server on startup and
reports a device ID and the number of sessions; the key is not part of that
report. If they ever start matching key activity against those check-ins, a key
with no app launch at all will stand out. Keep the load reasonable and do not run
production through a free key.

## How it is built

One file, `ccode_gateway.py`, Python standard library, about 590 lines. It binds
`127.0.0.1` only and never exposes itself. The response stream is forwarded in
chunks via `read1()` rather than buffered, otherwise the answer would arrive in
one piece at the end instead of gradually. Headers are assembled by one pure
function, `build_upstream_headers`; names are lowercased and own values are
written last.
