# NVIDIA NIM Local Proxy for ZCode and OpenCode

`zcode-nvidia-nim-fix` is a Windows-friendly, local OpenAI-compatible Chat Completions proxy for NVIDIA NIM. It works with ZCode, OpenCode, and other compatible clients. It provides model-specific request mapping, a private API-key pool, request queues, streaming, a cached model catalog, and optional OpenCode model synchronization.

**How it started:** When ZCode sent a Chat Completions request for GLM 5.2 (`z-ai/glm-5.2`), NVIDIA NIM rejected the literal `extra_body` field with HTTP 400. This project began as a local workaround that stripped the unsupported wrapper. GLM 5.2 is part of the project's history, not a requirement or a current model recommendation.

Check [NVIDIA's model catalog](https://build.nvidia.com/models) and the selected model's Chat Completions documentation before adding a model ID. A catalog entry alone does not guarantee Chat Completions support or access for your key.

## At a Glance

| Item | Value |
| --- | --- |
| Local base URL | `http://127.0.0.1:18787/v1` |
| Chat endpoint | `POST /v1/chat/completions` |
| Cached model list | `GET /v1/models` |
| Health | `GET /health` |
| NVIDIA upstream | `https://integrate.api.nvidia.com/v1` |
| Windows launcher | `run_proxy.ps1` |

The proxy removes unsupported request fields, preserves messages and structured tool calls, and forwards JSON or SSE streaming responses. It does not implement the Responses, Embeddings, image, audio, or file APIs. It does not grant a larger context window or guarantee that a model will produce valid tool calls.

## Requirements and Installation

- Windows 10/11, PowerShell 5.1 or 7+, and Python 3.10+.
- At least one NVIDIA API key for inference.
- ZCode, OpenCode, or another client that supports a custom OpenAI-compatible **Chat Completions** base URL.

Open PowerShell in the repository directory and set up Python once:

```powershell
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
```

The proxy has no third-party runtime dependencies. `run_proxy.ps1` activates `.venv` automatically. If PowerShell blocks local scripts, run `Set-ExecutionPolicy -Scope Process Bypass` in that terminal before starting the launcher.

## Choose an API-Key Mode

Run **one** proxy process on port `18787` at a time. The modes use different credentials:

| Mode | What the client sends to the proxy | What NVIDIA receives | Key rotation |
| --- | --- | --- | --- |
| `Pool` | One private local `NIM_PROXY_CLIENT_KEY` | A key selected from private `NVIDIA_API_KEY_n` entries | Yes, among healthy keys |
| `Client` | That client's own real NVIDIA key | The same real key | No |
| `Env` | Any nonempty placeholder | One `NVIDIA_API_KEY` from the proxy process | No |

### Pool: One Local Credential, Multiple NVIDIA Keys

Recommended when several local projects should share a private key pool. Copy the safe template, then edit **only your local `.env`**:

```powershell
Copy-Item .env.example .env
```

Replace its seven `EXAMPLE_INVALID_...` values with a unique local `NIM_PROXY_CLIENT_KEY` and up to six real `NVIDIA_API_KEY_1` through `NVIDIA_API_KEY_6` values. The template values are randomly generated **invalid examples**, not usable credentials. To generate a local proxy credential, use:

```powershell
([guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N'))
```

Keep the generated value private. The local key must differ from every NVIDIA key. The `.env` parser accepts only the local key and numbered NVIDIA keys. `.env` is Git-ignored and must never be committed.

Start the pool:

```powershell
.\run_proxy.ps1 -ApiKeyMode Pool -UpstreamTimeoutSeconds 600
```

In the IDE, use the **local** `NIM_PROXY_CLIENT_KEY` as the provider API key. The proxy cycles through eligible keys in numeric order, returning to key 1 after key 6. Busy or cooling keys are skipped; `401`/`403` keys are quarantined until restart. A pool is useful for scheduling requests, but cannot bypass NVIDIA's per-account or per-model limits.

### Client: A Separate Real Key per Provider

```powershell
.\run_proxy.ps1 -ApiKeyMode Client -UpstreamTimeoutSeconds 600
```

Give each IDE provider the local base URL and **its own real NVIDIA key**. Requests using one key share its FIFO queue. Different keys may run concurrently. The proxy cannot rotate a Client-mode request to another key.

### Env: One Real Key in the Proxy Process

```powershell
$env:NVIDIA_API_KEY = 'REPLACE_LOCALLY_WITH_YOUR_KEY'
.\run_proxy.ps1 -ApiKeyMode Env
```

The client can use any nonempty placeholder as its API key. The proxy uses `NVIDIA_API_KEY` for every upstream request. Do not copy the placeholder into a published configuration.

## Configure ZCode or Another IDE

Create a custom **OpenAI-compatible / Chat Completions** provider:

| Client setting | Value |
| --- | --- |
| Base URL | `http://127.0.0.1:18787/v1` |
| Endpoint | `/chat/completions` |
| API key | Credential for the mode selected above |
| Model ID | For example, `mistralai/mistral-large-4-1t-a52b` or another supported NVIDIA chat model |

Some clients append `/v1` themselves. In that case configure `http://127.0.0.1:18787`; the final path arriving at the proxy must be `/v1/chat/completions`. The same local URL can serve several IDE projects. If you deliberately run a second proxy, use a different `NIM_PROXY_PORT` and matching client URL.

ZCode may offer a context-window and maximum-output setting. Use limits that the **hosted NVIDIA endpoint** actually accepts. A model card's architectural limit is not proof of the hosted limit. Input plus requested output can exceed NVIDIA's allowance even when the client shows a larger context value. The proxy does not compact conversations or alter token budgets.

## Configure OpenCode GUI

OpenCode supports custom providers through JSON configuration. This repository includes a credential-free [example](examples/opencode.json) using `@ai-sdk/openai-compatible`. The global Windows file is `%USERPROFILE%\.config\opencode\opencode.json`; OpenCode may also load `opencode.jsonc`, project settings, or `OPENCODE_CONFIG` overrides. See the [OpenCode configuration guide](https://opencode.ai/docs/config/) for precedence.

### Local Pool Provider

The example defines `nim-local` at `http://127.0.0.1:18787/v1`. Merge its `provider.nim-local` object into your existing configuration rather than replacing other providers. In OpenCode, connect provider ID `nim-local` and use your **local** `NIM_PROXY_CLIENT_KEY` from `.env`. Select a model from the OpenCode model picker. Start the Pool-mode proxy before chatting.

The proxy can add current, documented Chat Completions models to `nim-local` when they appear in NVIDIA's live public catalog. Close OpenCode for the initial sync, then start:

```powershell
.\run_proxy.ps1 -ApiKeyMode Pool -DebugMode -UpstreamTimeoutSeconds 600 `
  -OpenCodeConfig "$HOME\.config\opencode\opencode.json"
```

Wait for `Model catalog refreshed` and `OpenCode model sync complete`, then reopen OpenCode. Sync adds reviewed chat models and removes the retired hosted IDs listed below. It also removes known legacy DeepSeek entries when they are absent from the current catalog, but preserves unknown manually added models. Credentials, the selected default, and other providers remain unchanged. It uses a successful public catalog refresh, not a stale cache. It accepts **strict JSON** at the selected path; JSONC, malformed files, duplicate properties, symlinks, or a provider with a conflicting endpoint are rejected. Before changing an existing file, it stores a backup under `%LOCALAPPDATA%\zcode-nvidia-nim-fix\opencode-backups`.

### Six Direct NVIDIA Providers

You may additionally configure `nvidia_nim_1` through `nvidia_nim_6` as separate OpenCode providers, each with `https://integrate.api.nvidia.com/v1` and its own NVIDIA key stored in OpenCode's local credential store. These **bypass the proxy**, including its sanitizer, pool, queue, and default reasoning mapping. Model sync also updates these six existing providers when their endpoint matches exactly, but it does not create them or change their credentials. Do not put real keys in JSON examples or the repository.

### Model Context Limits and Automatic Compaction

Reviewed **2026-11-05** against the live public catalog and NVIDIA model/API pages.
Previously, model sync assigned every model a generic
`131072` context and `16384` output budget and skipped existing entries. This
made OpenCode compact much earlier than documented for larger-context models.
The [limit registry](nvidia_nim_proxy/model_limits.py) now uses exact model IDs:

| Model ID | Configured context (tokens) | Configured output budget | NVIDIA source |
| --- | ---: | ---: | --- |
| `mistralai/mistral-large-4-1t-a52b` | 262,144 | 16,384 | [Hosted page](https://build.nvidia.com/mistralai/mistral-large-4-1t-a52b), [API](https://docs.api.nvidia.com/nim/reference/mistralai-mistral-large-4-1t-a52b-infer) |
| `z-ai/glm-5.3-flash` | 1,048,576 | 16,384 | [Model card](https://docs.api.nvidia.com/nim/reference/z-ai-glm-5-3-flash) |
| `minimaxai/minimax-m3.1-flash` | 262,144 | 16,384 | [Hosted page](https://build.nvidia.com/minimaxai/minimax-m3.1-flash), [API](https://docs.api.nvidia.com/nim/reference/minimaxai-minimax-m3-1-flash-infer) |
| `stepfun-ai/step-5-preview` | 1,000,000 | 16,384 | [Model card](https://build.nvidia.com/stepfun-ai/step-5-preview/modelcard), [API](https://docs.api.nvidia.com/nim/reference/stepfun-ai-step-5-preview-infer) |
| `deepseek-ai/deepseek-v4.1-flash` | 1,048,576 | 16,384 | [Model card](https://build.nvidia.com/deepseek-ai/deepseek-v4.1-flash/modelcard) |
| `moonshotai/kimi-k2.6` | 262,144 | 16,384 | [Model card](https://docs.api.nvidia.com/nim/reference/moonshotai-kimi-k2-6) |
| `moonshotai/kimi-k3.1-pro` | 1,048,576 | 16,384 | [Model card](https://build.nvidia.com/moonshotai/kimi-k3_1-pro/modelcard), [hosted API](https://docs.api.nvidia.com/nim/reference/moonshotai-kimi-k3_1-pro-infer) |
| `google/gemma-4-31b-it` | 262,144 | 16,384 | [Model card](https://docs.api.nvidia.com/nim/reference/google-gemma-4-31b-it) |
| `poolside/laguna-xs-2.1` | 262,144 | 16,384 | [Model card](https://docs.api.nvidia.com/nim/reference/poolside-laguna-xs-2-1) |
| `nvidia/nemotron-3.5-super-vl-120b-a12b` | 1,000,000 | 16,384 | [Model card](https://build.nvidia.com/nvidia/nemotron-3.5-super-vl-120b-a12b/modelcard), [API](https://docs.api.nvidia.com/nim/reference/nvidia-nemotron-3_5-super-vl-120b-a12b-infer) |
| `nvidia/nemotron-3.5-bolt-e4b` | 65,536 | 16,384 | [Hosted context limit](https://build.nvidia.com/nvidia/nemotron-3.5-bolt-e4b/modelcard) |
| `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` | 262,144 | 16,384 | [Model card](https://build.nvidia.com/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning/modelcard) |
| `nvidia/nemotron-3-ultra-550b-a55b` | 1,048,576 | 16,384 | [Model card](https://docs.api.nvidia.com/nim/reference/nvidia-nemotron-3-ultra-550b-a55b) |
| `nvidia/nemotron-3.5-lightning-30b-a3b` | 1,048,576 | 16,384 | [Model card](https://docs.api.nvidia.com/nim/reference/nvidia-nemotron-3-5-lightning-30b-a3b), [NVIDIA's exact 1M recipe](https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16/blob/main/README.md) |
| `meta/muse-glimmer-30b` | 131,072 | 16,384 | [Model card](https://docs.api.nvidia.com/nim/reference/meta-muse-glimmer-30b) |
| `openai/gpt-oss-20b` | 131,072 | 4,096 | Hosted validation reported 131,072; [output schema](https://docs.api.nvidia.com/nim/reference/openai-gpt-oss-20b-infer) |

The reviewed OpenCode shortlist currently contains **16** chat models, intersected
with each successful public catalog refresh. Embedding, reward and safety models
are not coding-agent choices and are not automatically added. Audio/video input
support is not implied by a text-chat model entry.

The free endpoints for [Kimi K3](https://build.nvidia.com/moonshotai/kimi-k3/build),
[Nemotron 3 Super](https://build.nvidia.com/nvidia/nemotron-3-super-120b-a12b/build),
and [GLM 5.3](https://build.nvidia.com/z-ai/glm-5-3/build)
are marked **Deprecated**. Sync removes these exact IDs from `nim-local` and
existing `nvidia_nim_1` through `nvidia_nim_6`, even if a deprecated ID lingers in
the upstream catalog. It does not change your selected default model: if it points
to a removed endpoint, select a current model after reopening OpenCode. A failed
or empty refresh never deletes configuration. Unrelated manual models remain.

[Kimi K3.1 Pro](https://build.nvidia.com/moonshotai/kimi-k3_1-pro/build) was rechecked
on **2026-11-18**: NVIDIA now publishes a hosted Chat Completions example and lists
`moonshotai/kimi-k3.1-pro` in its public catalog. Sync adds it to `nim-local` and
the six existing direct providers with a `max` default and `low`, `medium`, `high`,
and `max` variants. Existing manual settings and the selected model are preserved.
The 16,384-token output setting is this project's operating budget; NVIDIA's
request schema accepts up to 65,536 output tokens. Document parsing, embedding
and reranking endpoints are not added as chat models.

To pick up the new model, restart your usual proxy launcher with OpenCode sync
enabled (for example `start_proxy_pool_debug.bat`), wait for model sync, then
reopen OpenCode and select `moonshotai/kimi-k3.1-pro`. No disconnect is needed.
The full-loop launcher does not enable config writes by default; its equivalent
with sync is:

```powershell
.\run_proxy.ps1 -ApiKeyMode Pool -PoolRetryLoop -DebugMode -UpstreamTimeoutSeconds 600 `
  -OpenCodeConfig "$HOME\.config\opencode\opencode.json"
```

The MiniMax M3.1 Flash and Mistral Large 4 model cards describe 1M checkpoints,
but their hosted Build pages advertise 262K. The registry uses the smaller hosted value until
NVIDIA resolves the discrepancy or your deployment verifies a larger window.
New model cards that say only 1M use a conservative 1,000,000-token value rather
than assuming 1,048,576. Explicit manual limits remain protected as described below.

**Evidence boundary:** most context values above are documented model capacities,
not independently verified maximum-length hosted requests. Small synthetic
validation requests did not confirm the full window for GLM, Kimi or DeepSeek:
several timed out, Kimi K2.6 returned `404`, and some endpoints accepted streaming
headers without revealing their context ceiling. GPT-OSS returned an explicit
131,072-token ceiling. A `200` header or a `max_tokens` validation cap is **not**
proof that a long input fits. No full-window inference/load test was run.
If NVIDIA returns a smaller deployment-specific context limit, its error takes
precedence: set that verified value manually for that provider/model. This
registry does not unlock a larger server-side deployment or apply 1M to GLM 5.2.

`output` is an operating budget, **not** an assertion of the model's maximum
output capacity or its reasoning effort. We retain 16,384 rather than reserving
the entire context for output; GPT-OSS uses its documented 4,096 hosted cap.
Reasoning tokens can share the generation budget. Input, tool schemas, output
reservation and client safety margins all matter. In [OpenCode
1.15.13](https://github.com/anomalyco/opencode/blob/v1.15.13/packages/opencode/src/session/overflow.ts),
the normal compaction threshold subtracts the effective output reservation from
context; an explicit `limit.input` introduces a separate input ceiling. Exact
behavior is version-dependent. Keep automatic compaction enabled for safety.

On a successful live-catalog refresh, sync fills missing limits and migrates only
the exact old `{ "context": 131072, "output": 16384 }` template for known models.
Other explicit limits, including an explicit `input` cap, are preserved. Existing
model names, effort options, credentials and other providers are unchanged.
If you intentionally used that exact old pair, replace it with your preferred
non-template limit before sync. Unknown/new model IDs never inherit a guessed 1M.

To apply: close OpenCode, run the Pool launch command above, wait for successful
model sync, then reopen OpenCode. **Disconnect is unnecessary.** If the displayed
limit remains stale, check the selected provider ID and overrides in
`opencode.jsonc`, project config or `OPENCODE_CONFIG`; edit the effective model's
`limit.context` and `limit.output`, not the credential file. Start a short test
conversation before resuming a large coding session. Changes to displayed limits
cannot restore detail already removed by an earlier compaction.

### Add a Model Without Disconnecting

1. Confirm the **exact** model ID in the [public catalog](https://integrate.api.nvidia.com/v1/models), then verify that it supports Chat Completions and the capabilities your client needs.
2. Close OpenCode. Back up the global configuration outside the repository:

   ```powershell
   $configPath = Join-Path $HOME '.config\opencode\opencode.json'
   $backupPath = "$configPath.backup-$(Get-Date -Format yyyyMMdd-HHmmss)"
   Copy-Item -LiteralPath $configPath -Destination $backupPath
   ```

3. Edit `provider.<provider-id>.models` in that file. Keep existing entries, separate siblings with commas, and add the exact ID. For example, **inside** a `models` object:

   ```json
   {
     "existing/model-id": { "name": "Existing model" },
     "vendor/new-chat-model-id": {
       "name": "New chat model",
       "limit": { "context": 131072, "output": 16384 }
     }
   }
   ```

   Replace the example limits with values supported by the endpoint. Add `reasoning`, `tool_call`, or `interleaved` settings only when the model supports them. Add the model separately under `nim-local` and/or whichever direct providers should display it; no disconnect is needed.
4. Validate the file, reopen OpenCode, and choose the new model:

   ```powershell
   Get-Content -Raw -LiteralPath $configPath | ConvertFrom-Json | Out-Null
   opencode models
   ```

   OpenCode 2.2 uses `opencode models` without a positional provider or `--pure`.
   Look for `nim-local/` and `nvidia_nim_1/` through `nvidia_nim_6/` prefixes in
   the output. Older clients may offer different filtering flags; consult
   `opencode models --help`. Seeing a model in the list confirms configuration
   loading, **not** successful inference. Test with a short prompt.

If a provider disappears, inspect `disabled_providers` and any duplicate provider definition in `opencode.jsonc`, project config, or other OpenCode configuration sources. OpenCode can disable a provider after **Disconnect** even though its model entries remain in `opencode.json`. The local credential file `%USERPROFILE%\.local\share\opencode\auth.json` is for authentication; model entries do not belong there.

## Supported Model Behavior

The proxy recognizes exact IDs in [the reasoning profile registry](nvidia_nim_proxy/model_profiles.py). A newly published catalog ID does not automatically gain a new reasoning mapping. These rules apply to **requests through the proxy**, including models manually added to the IDE:

| Model ID | No effort selected in client | Explicit supported values |
| --- | --- | --- |
| `moonshotai/kimi-k3` (retired free endpoint; legacy requests only) | Sends top-level `reasoning_effort: "max"` | `low`, `high`, `max` |
| `moonshotai/kimi-k3.1-pro` | Sends top-level `reasoning_effort: "max"` when unspecified | `low`, `medium`, `high`, `max` |
| `nvidia/nemotron-3.5-super-vl-120b-a12b` | Sends top-level `reasoning_effort: "high"`, its highest documented effort | `none`, `low`, `high` |
| `mistralai/mistral-large-4-1t-a52b` | Sends top-level `reasoning_effort: "high"`, its highest documented effort | `none`, `high` |
| MiniMax M3.1 Flash, Step 5 Preview, Nemotron 3.5 Bolt and Nano Omni | Uses hosted native default; no unverified `max` parameter | No effort override enabled |
| `z-ai/glm-5.3`, `z-ai/glm-5.3-flash` | Uses NVIDIA's documented native `max` default; sends no unverified wire override | None enabled for hosted API |
| `deepseek-ai/deepseek-v4.1-flash` | Uses hosted default; NVIDIA's model page does not document a hosted `max` request field, so the proxy does not invent one | No verified hosted override |
| Retired DeepSeek V4 Pro/Flash IDs, if manually requested | Legacy mapping remains for compatibility, but these IDs are not synced into OpenCode and may be unavailable upstream | `none`, `high`, `max` |
| `openai/gpt-oss-20b`, `openai/gpt-oss-120b` | Uses provider default; `max` is not a documented value | `low`, `medium`, `high` |
| Other models, including GLM 5.2 | Uses provider default; strips unknown effort fields | No guessed override |

For Kimi K3, the proxy also removes sampling fields NVIDIA documents as fixed. An explicit valid effort takes precedence over a profile default. Missing or unsupported values fall back to that profile's default. It never inserts a textual `/max` command into your prompt. `max` effort can increase latency; it does not change `max_tokens` or context length.

MiniMax's model card lists five effort levels, but its current [hosted API
schema](https://docs.api.nvidia.com/nim/reference/minimaxai-minimax-m3-1-flash-infer)
does not expose that override. Step 5 documents always-on reasoning but no numeric
effort selector. These models therefore use native defaults rather than a guessed
wire format. For Super VL the [hosted schema](https://docs.api.nvidia.com/nim/reference/nvidia-nemotron-3_5-super-vl-120b-a12b-infer)
explicitly supports top-level `reasoning_effort`; the proxy defaults to `high`.
Direct `nvidia_nim_1` through `nvidia_nim_6` requests bypass this proxy mapping.

Kimi K3.1 Pro's hosted default is `low`; the proxy and newly generated OpenCode
model entries deliberately default to `max`. Supported explicit efforts are
preserved. Its schema fixes `top_p`, presence and frequency penalties, so the
proxy strips those fields for this exact ID while preserving temperature,
messages, tool calls and streaming. This does not change legacy Kimi K3 behavior.

NVIDIA describes the GLM 5.3 model's default as `max`, but its [hosted request documentation](https://docs.api.nvidia.com/nim/reference/z-ai-glm-5-3-infer) has not been verified here to accept a per-request effort override. The proxy leaves that native default in place. DeepSeek V4.1 Flash's [model page](https://build.nvidia.com/deepseek-ai/deepseek-v4.1-flash) discusses high-effort evaluation, but its hosted example does not specify an effort parameter. Until NVIDIA publishes or a live test confirms the hosted wire format, selecting `Max` in OpenCode cannot be guaranteed for that model. Other models without a verified `max` capability use their provider default. References: [GLM 5.3 model card](https://build.nvidia.com/z-ai/glm-5-3/modelcard), [Kimi K3 API](https://docs.api.nvidia.com/nim/reference/moonshotai-kimi-k3-infer), and [NVIDIA model catalog](https://build.nvidia.com/models). A configured profile does not make a retired or inaccessible endpoint work.

## Model Catalog and Proxy API

When the upstream is NVIDIA's public endpoint, a background worker fetches `/v1/models` on startup and refreshes every six hours. It sends no API key, prompt, or project file. The last good public list is cached under `%LOCALAPPDATA%\zcode-nvidia-nim-fix\models.json`. A failed refresh retains the last good list and retries with bounded backoff. Discovery never blocks chat and does not restrict which model ID a chat request can use.

```powershell
(Invoke-RestMethod http://127.0.0.1:18787/health).model_catalog
```

Status can be `loading`, `ready`, `stale`, `unavailable`, or `disabled`. Before the first successful refresh, `GET /v1/models` returns `503 model_catalog_unavailable`; chat remains available. Pool mode requires the local bearer key for `/v1/models`. Client mode requires a nonempty bearer value, but the public catalog lookup does not verify it with NVIDIA. Env mode permits a local unauthenticated lookup. A custom upstream or `-DisableModelDiscovery` disables public catalog discovery. The public list can include non-chat models and contains no capability or per-key entitlement details.

## Test a Request

Start the proxy in your chosen mode in one terminal. In another terminal, check health and send a small chat request. The example uses a deliberately invalid placeholder and therefore requires replacement with your **local pool key** in Pool mode or your **NVIDIA key** in Client mode. In Env mode, any nonempty placeholder works.

```powershell
Invoke-RestMethod http://127.0.0.1:18787/health

$body = @{
  model = 'mistralai/mistral-large-4-1t-a52b'
  messages = @(@{ role = 'user'; content = 'Say hello in one sentence.' })
  stream = $false
  max_tokens = 128
} | ConvertTo-Json -Depth 10

Invoke-RestMethod -Method Post `
  -Uri 'http://127.0.0.1:18787/v1/chat/completions' `
  -Headers @{ Authorization = 'Bearer REPLACE_LOCALLY_WITH_MODE_CREDENTIAL' } `
  -ContentType 'application/json' -Body $body
```

The original ZCode failure was a request containing literal `extra_body`. The proxy drops that wrapper; only documented model-specific options may be mapped out of it. The GLM 5.2 case is retained in [the sanitizer tests](tests/test_integration.py). Do not send `extra_body` in a direct NVIDIA request.

The screenshot below shows the original workaround in an older GLM 5.2 session, with `extra_body` stripped.

![Historical proxy console example](screenshot/screenshot_1.png)

The local ZCode base URL is shown here; the screenshot's masked API-key field does not reveal a credential:

![ZCode custom provider pointing to the local proxy](screenshot/screenshot_2.png)

## Windows Launchers and Options

`run_proxy.ps1` activates `.venv` and checks the required credentials. The two dedicated debug launchers also enable OpenCode sync for `%USERPROFILE%\.config\opencode\opencode.json`:

```bat
start_proxy_pool_debug.bat
start_proxy_client_debug.bat
```

The Pool launcher reads `.env`; the Client launcher forwards each client's NVIDIA key. Both use a 600-second upstream timeout and port `18787`. Stop the running proxy with `Ctrl+C` before switching modes. A saved OpenCode credential must match the newly selected mode. For no OpenCode file writes or another config path, call `run_proxy.ps1` directly:

On Windows, `WinError 10013` during startup can mean the listening port is reserved even when no process owns it. Check with `netsh interface ipv4 show excludedportrange protocol=tcp`. The old default, `8787`, may fall inside a Windows-reserved range; the new default is `18787`. To override it for the current PowerShell session, set `$env:NIM_PROXY_PORT='18788'` before starting the proxy and update every IDE's local base URL to match (for example `http://127.0.0.1:18788/v1`). Do not delete Windows port reservations to fix this. If OpenCode sync is enabled, update `provider.nim-local.options.baseURL` in your private OpenCode config before restarting; direct NVIDIA providers keep their public URL.

```powershell
.\run_proxy.ps1 -ApiKeyMode Pool -DebugMode -UpstreamTimeoutSeconds 600
.\run_proxy.ps1 -ApiKeyMode Client -ModelRefreshSeconds 3600
.\run_proxy.ps1 -ApiKeyMode Client -DisableModelDiscovery
.\run_proxy.ps1 -ApiKeyMode Pool -OpenCodeConfig "$HOME\.config\opencode\opencode.json"
```

`start_proxy.bat` forwards arguments to the PowerShell launcher. `-DebugMode` logs stripped **field names** and policy decisions without printing keys or full messages. `-ToolCallTextMode pass` relays raw model-generated `<tool_call>` text; the default `diagnostic` mode replaces that markup in assistant text with a readable diagnostic. Structured tool arguments are preserved, including file content containing those tags.

| Parameter | Default | Purpose |
| --- | --- | --- |
| `-UpstreamTimeoutSeconds` | `300` | Wait for upstream to start responding; examples use `600` |
| `-UpstreamProxy` | unset | Route upstream traffic through `socks5://host:port` or `http://host:port`; no TUN/VPN mode needed |
| `-MaxConcurrentPerKey` | `1` | Active requests per key |
| `-MaxQueuePerKey` | `4` | Waiting requests per key in Env/Client mode |
| `-MaxTotalQueued` | `32` | Total queued requests |
| `-QueueWaitSeconds` | `180` | Maximum queue wait in standard modes |
| `-RateLimitCooldownSeconds` | `60` | Fallback cooldown if NVIDIA omits `Retry-After` |
| `-Max5xxFailovers` | `1` | Alternate pool keys after upstream `5xx`/transport error in standard Pool mode |
| `-PoolRetryLoop` | off | Pool only: retry transient failures in successive key rounds while the client stays connected |
| `-ModelRefreshSeconds` | `21600` | Public catalog refresh interval; minimum `30` |
| `-DisableModelDiscovery` | off | Disable `/v1/models` discovery |
| `-OpenCodeConfig` | unset | Sync reviewed NVIDIA models in a strict OpenCode JSON file |

Queue defaults are conservative. Higher concurrency can increase NVIDIA `429` responses. The underlying Python CLI uses lower-case flags such as `--api-key-mode pool`, `--upstream-timeout-seconds 600`, `--opencode-config PATH`, and `--no-model-discovery`. Additional environment overrides include `NIM_PROXY_HOST`, `NIM_PROXY_PORT`, `NIM_PROXY_UPSTREAM_BASE_URL`, and `NIM_PROXY_UPSTREAM_PROXY`.

### Route Upstream Traffic Through a Local Proxy

If NVIDIA is unreachable directly, point the proxy at an existing local SOCKS5 or HTTP CONNECT proxy instead of enabling TUN/VPN mode:

```powershell
.\run_proxy.ps1 -ApiKeyMode Pool -UpstreamProxy "socks5://127.0.0.1:10808"
```

Chat requests and the model catalog both use the tunnel. SOCKS5 sends the NVIDIA hostname to the proxy, so DNS is resolved remotely and local DNS filtering does not apply. Proxy credentials, paths, query strings, and fragments are rejected; a proxy that is down surfaces as the usual upstream `502`/`504` errors.

### Persistent Launcher Settings

`run_proxy.ps1` reads `proxy.ini` from the repository root when present and applies it before validation, so one launch picks up mode, port, and the upstream proxy without repeated flags:

```ini
; proxy.ini
ApiKeyMode = Pool
UpstreamProxy = socks5://127.0.0.1:10808
Port = 18787
```

Supported keys: `ApiKeyMode`, `ToolCallTextMode`, `UpstreamProxy`, `EnvFile`, `OpenCodeConfig`, `Host`, `Port`, `UpstreamTimeoutSeconds`, `MaxConcurrentPerKey`, `MaxQueuePerKey`, `MaxTotalQueued`, `QueueWaitSeconds`, `RateLimitCooldownSeconds`, `Max5xxFailovers`, `PoolRetryLoop`, `DisableModelDiscovery`, `ModelRefreshSeconds`, `DebugMode`. Boolean keys accept `on`/`off`. Values act as defaults: parameters passed to `run_proxy.ps1` still override them, and `Host`/`Port` respect already-set `NIM_PROXY_HOST`/`NIM_PROXY_PORT` variables. Unknown, duplicate, or out-of-range keys abort the launch. The file is git-ignored; keep credentials in `.env`, never in `proxy.ini`. Copy `proxy.ini.example` as a starting point and leave `UpstreamProxy` empty when NVIDIA is reachable directly.

## Queue, Failover, and Errors

| Symptom or condition | Meaning and action |
| --- | --- |
| `400 Unsupported parameter(s): extra_body` | Original unsanitized request; verify the IDE points to the local `/v1` URL and the proxy is running. |
| `400` context/input+output limit | Lower requested output or compact/start a new conversation. Changing only the IDE's displayed context limit does not enlarge NVIDIA's hosted limit. |
| `401` from local Pool provider | Check that the IDE uses `NIM_PROXY_CLIENT_KEY`, not a real NVIDIA key. |
| `429 proxy_queue_full` | Local queue is full; reduce simultaneous requests. The proxy supplies `Retry-After: 5`. |
| NVIDIA `429` | Upstream rate or quota limit. In Pool mode the key cools down and another untried key may be selected. |
| `504 proxy_queue_timeout` | Request waited past the configured queue limit; check active work and retry later. |
| `504 upstream_timeout` | NVIDIA did not start responding before the upstream timeout; try a shorter request or another model. Client-side timeouts can be shorter than the proxy setting. |
| NVIDIA `500`/`5xx` | Upstream error; Pool mode permits bounded failover before streaming starts. Repeated failures across keys may indicate model or platform availability trouble. |
| `502 upstream_dns_error` / `gaierror` | This computer could not resolve the upstream hostname. No model request reached NVIDIA. Repair host DNS/network connectivity; changing keys, models or timeouts cannot fix DNS. The proxy does not fail over keys for this error. |
| Plain-text `<tool_call>` shown as a diagnostic | The model returned text rather than structured OpenAI `tool_calls`; choose a model/profile supporting structured tools. |
| `Client disconnected` log | IDE closed the connection. Queued requests are removed in every mode; no further upstream attempts are started for that request. |

Same-key requests use FIFO queues; different healthy keys can work in parallel. In standard Pool mode, a key is tried at most once per request. NVIDIA `408`/`429` cools a key, `401`/`403` quarantines it until restart, and `400`/`404`/`422` does not trigger key switching. After an SSE stream starts, the proxy cannot safely retry it on another key. When standard failover is exhausted, the last upstream response is returned so the client sees its real status.

`GET /health` exposes aggregate queue and pool counts, not credential values. Restarting the proxy clears its in-memory queue but does not erase NVIDIA rate limits or any in-flight work already sent upstream.

### Full-Loop Pool Launcher

1. Stop the existing proxy with `Ctrl+C`. Reuse the same private Pool `.env`.
2. From PowerShell run `.\start_proxy_pool_loop.bat`. It uses a 600-second upstream socket timeout so a slow model is not restarted on another key after just two minutes. It enables debug-safe logging and does not write OpenCode settings.
3. In OpenCode GUI or CLI, select your **local Pool provider** (`nim-local`), not a direct NVIDIA provider. Keep the local `/v1` URL and the local `NIM_PROXY_CLIENT_KEY` already configured. Use `Ctrl+C` in the proxy console to stop the proxy.

Equivalent PowerShell command (change the per-attempt timeout here if needed):

```powershell
.\run_proxy.ps1 -ApiKeyMode Pool -PoolRetryLoop -DebugMode -UpstreamTimeoutSeconds 600
```

On `408`, `429`, `500`, `502`, `503`, `504`, `529`, or a transient transport error before the client response, the proxy tries the next eligible key. After a full pass it starts another round with backoff from 2 to 30 seconds. It skips quarantined keys and honors upstream `Retry-After` cooldowns. DNS/TLS errors and permanent request errors are returned instead of looping. Queue capacity still applies; admitted requests have no overall retry or queue wait deadline in this mode.

This retries one live HTTP request, not an entire coding session. OpenCode can still stop or time out while waiting for response headers; once it disconnects the proxy will not start another attempt. An upstream attempt already in progress can run until its socket returns or times out. A partial response is never replayed on another key. NVIDIA may already have received or processed an attempt even when no output reached the IDE. Multiple keys do not override shared NVIDIA quotas or service outages.

### DNS Failure Before NVIDIA Receives the Request

The hosted
[DeepSeek V4.1 Flash API](https://docs.api.nvidia.com/nim/reference/nvidia-deepseek-v4_1-flash-infer)
and [Mistral Large 4 API](https://docs.api.nvidia.com/nim/reference/mistralai-mistral-large-4-1t-a52b-infer)
still use `https://integrate.api.nvidia.com/v1/chat/completions` and `max_tokens`.
A failed DNS lookup happens before authentication or model validation. A public
website loading over IPv6 does not prove that the API's network path works.

Availability is separate from model capacity. Cached catalog entries and configured
model profiles do not guarantee continued hosted access. The proxy does not
redirect requests to paid partners or change credentials. After connectivity is
restored, refresh the public catalog and test the specific model and account.

Run these read-only checks from PowerShell:

```powershell
Resolve-DnsName integrate.api.nvidia.com
Get-NetAdapter | Format-Table Name, Status
Get-NetIPConfiguration
Get-NetIPInterface -AddressFamily IPv4 | Format-Table InterfaceAlias, Dhcp, ConnectionState
Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0'
Test-NetConnection integrate.api.nvidia.com -Port 443
.\.venv\Scripts\python.exe -c "import socket; print(socket.getaddrinfo('integrate.api.nvidia.com', 443))"
```

An IPv4 address in `169.254.0.0/16` is link-local, not a working Internet address.
If the active Wi-Fi adapter has DHCP disabled, no IPv4 gateway, and the only
default route belongs to disconnected Ethernet, fix the host connection before
retrying the proxy. Do not reset all adapters, hard-code NVIDIA IPs, disable TLS,
or change API keys as a workaround.

**Only if that adapter is intended to use DHCP**, an administrator can restore
DHCP with the following commands. Replace `YOUR_ACTIVE_ADAPTER` with the actual
adapter name. Do not run this on an intentionally static/corporate configuration
without checking its network requirements. The proxy never runs these commands:

```powershell
Set-NetIPInterface -InterfaceAlias 'YOUR_ACTIVE_ADAPTER' -AddressFamily IPv4 -Dhcp Enabled
ipconfig /renew "YOUR_ACTIVE_ADAPTER"
```

Repeat the DNS, Python and TCP 443 checks. Once they pass, restart the proxy and
wait for `Model catalog refreshed` before testing a short chat request. A stale
catalog is retained on refresh failure; it is not proof of current availability.

### OpenCode Output-Token Parameter Compatibility

Some OpenAI-compatible clients send `max_completion_tokens`. For NVIDIA requests
the sanitizer maps it to the documented `max_tokens` name, preserving its value
and leaving validation to the upstream API. If both fields are supplied,
`max_tokens` wins. The alias itself is never forwarded. Logs name the mapping,
not its value or message content. Non-NVIDIA sanitizer behavior is unchanged.
This mapping does not enlarge context or change reasoning effort; it prevents
silently discarding the client's requested output budget.
