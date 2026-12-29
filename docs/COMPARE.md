# How it compares

This is how things stood on 29 December 2026, from each project's page or paper. For OpenGuardrail and the FIDES gateway I had only what others wrote about them. If I got yours wrong, [tell me](https://github.com/kkschauhan/customshouse/issues) and I'll fix it.

The question I care about is narrow: **when an agent sends a value, does the tool know who wrote it?**

| Project | What it decides on | How it knows who wrote a value | Browser requests | Pick it when |
| --- | --- | --- | --- | --- |
| **Customshouse** | Each value in a request or tool call | Compares it with the user's words and with everything the agent read | Yes | Your agent fills in forms or pays people on sites you don't control |
| [CaMeL](https://arxiv.org/abs/2503.18813) (Google DeepMind) | A program written from the user's request alone | Tracks it through its own interpreter | No | You are building the agent and want the strongest guarantees |
| [FIDES](https://github.com/microsoft/fides) and its [gateway](https://github.com/microsoft/fides-gateway) (Microsoft) | Labels carried through the agent, or through an MCP gateway | The label a tool puts on its data | No | Your tools can label what they return |
| [SPIDES](https://arxiv.org/abs/2610.24277) (Microsoft) | Clicks, typing and other browser actions | Labels the site's operator adds to the page | Yes | You run the sites the agent uses |
| [Warden](https://github.com/lil-aditya/warden) | Tool calls | Traces arguments back to earlier tool results | Not mentioned | You want tool calls checked, with optional model-based layers on top |
| [OpenGuardrail](https://www.marktechpost.com/2026/12/15/alibaba-openguardrail-ai-agent-guardrails/) (Alibaba) | Risky MCP calls and rollouts, with an approval tied to the exact arguments | It doesn't | No | You want proof attached before a destructive change |
| [agentgateway](https://agentgateway.dev/) | Which agent may reach which model or tool | It doesn't | No | You need one gateway for all agent traffic |
| [LlamaFirewall](https://arxiv.org/abs/2505.03574) (Meta) | Whether text looks like an attack, or the agent has drifted from its task | It doesn't | No | You want a scanner around the model |

Most of these work well together. A gateway decides whether an agent may call the bank at all. This decides whether the account number was yours.

## Where the others are better

- **CaMeL and SPIDES are stronger where they fit.** CaMeL's planner never sees untrusted data. SPIDES has labels where this has to infer.
- **This reads your sentence by rules.** An odd sentence can be misread, and then it asks when it needn't.
- **It asks more than people would like.** On AgentDojo, 43 of 97 tasks finish with nobody asked.
- **It is alpha, and one person's work.** Several of these have a company behind them.

## What I learned from them

- *Copied data stays untrusted.* Warden keeps a stranger's value marked even after the agent saves it somewhere safe and reads it back. Mine didn't, for pages you list as trusted. Fixed in 0.4.0.
- *Forged records are worse than hidden orders.* [Agent Data Injection](https://arxiv.org/abs/2607.05120) shapes a stranger's text to look like another record, so nothing in it reads like an instruction. Running their benchmark showed that 26 of 35 such attacks got past a person who approves everything. Tool answers are now kept as records, and none do. [The numbers, and what still gets through.](https://github.com/kkschauhan/customshouse#on-text-that-pretends-to-be-data)
- *Assume the attacker has read your rules.* [This study](https://arxiv.org/abs/2606.26479) points out that defences of this kind have hardly been tested that way, and that asking people to approve things gives an attacker someone to talk into it. Both are true here. Drills help with the second. For the first, [please try](https://github.com/kkschauhan/customshouse/blob/main/SECURITY.md).
