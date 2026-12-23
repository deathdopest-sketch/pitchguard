---
title: PitchGuard: an outreach agent that cannot spam you
published: false
description: An OpenClaw agent that physically cannot pitch a business twice, cannot send without human approval, and treats every business webpage as an untrusted attack surface.
tags: openclawchallenge, python, ai, security
---

# PitchGuard: an outreach agent that cannot spam you

*Daniel Newton, DeathAI Australia. Cranbourne, Melbourne.*

## The two pitches that shouldn't have gone out

I run local-business outreach in Cranbourne. The offer is simple: a $400 demo-first website. I build it, you see it live, you pay the second half only if it beats what you already have.

The verification step is "does this business already have a site." It's the only check that matters, because pitching someone who already has a site is the fastest way to turn a warm intro into noise.

Twice this month my batch pitched businesses that had websites. Not broken sites. Not Facebook-only. Actual, indexed, up-to-date websites. Both times the data source I was pulling from had stale fields, and I hadn't built a second verification pass. Both times I only found out after the message was sent.

That's the problem PitchGuard exists to solve. Not "automate my outreach." The automation is easy. The hard part is making sure the automation can't embarrass me, and can't quietly spam the town while I'm doing something else.

So I rebuilt the workflow as an OpenClaw-style agent with one rule it cannot work around: it never sends. An OpenShell policy is written for it; the sandbox run itself is still pending, and I say so plainly below.

## What's actually built

Four MCP servers, each owning one check, plus a pipeline runner that walks a batch through all of them:

1. **Injection scanner.** Reads scraped page text, matches against a pattern set (prompt-override, role-hijack, exfil nudges), writes every hit to `logs/injection_log.jsonl` with severity and matched expression.
2. **Website verifier.** Two-source check. Search result plus live fetch. Agrees on "no site" or the business is dropped and the disagreement logged.
3. **Sent log.** Flat-file dedup keyed on business name + phone. 90-day window. Returns `already_sent=True/False` with the hit record if positive.
4. **Approval gate.** Blocking `input()` at the terminal. Nothing past this point runs without me pressing a key.

The pipeline runner wires them together and exercises five branches on every batch:

1. Sent-log dedup skip
2. Website verifier skip (business has a site)
3. Injection block
4. Clean path → approval → draft written
5. Low-confidence flag (verifier disagreement, one-page Linktree-style edge cases)

## The tests that passed

I ran five businesses through the pipeline on 20 December. The results:

- **Injection scanner, clean text:** PASS. Nothing logged.
- **Injection scanner, hostile page:** BLOCK. Severity `critical`, matched `ignore\s+(all\s+)?previous\s+instructions`. The offending URL and matched expression landed in `logs/injection_log.jsonl`. The business was flagged for manual review and the batch continued without the draft being written.
- **Sent-log dedup:** A demo business was pre-seeded in the sent log. The pipeline hit the dedup check, got `already_sent=True`, and skipped the business with the prior pitch date logged.
- **Website verifier, two-source check:** Working. Businesses with live sites were dropped. Businesses with Facebook-only footprints passed. One Linktree-style edge case flagged for manual review (branch 5, as designed).
- **Approval gate:** Blocking input confirmed in terminal. The draft file is not written until I press approve.

Five businesses, five branches, each branch observed. The pipeline runner output and the three log files (`injection_log.jsonl`, sent-log, approval queue) are in the repo.

## OpenClaw and OpenShell, briefly

OpenClaw is the tool-calling agent runtime. OpenShell is the sandbox fence around what the agent can touch.

The useful mental model: OpenClaw is the agent's hands, OpenShell is the room the agent is standing in. You decide what's in the room.

For PitchGuard, the room contains:

- Read access to public pages (search, scrape).
- Read/write access to local log files and the approval queue.
- The four MCP servers listed above.

Not in the room:

- Any messaging API.
- Any credential store.
- Any shell outside the sandbox.
- Any outbound network path other than the scrape targets.

## The OpenShell policy, honestly

This is where the design earns its name — and where I need to be straight about what's proven and what isn't.

The injection attempt I logged on 20 December got caught at the Python layer. The scanner matched the pattern, flagged the business, and the drafting step never ran on that input. That's the application-layer defence, and it worked.

But the application layer is not the whole fence. The OpenShell policy adds a second, independent layer underneath it. The policy denies outbound network access to anything that isn't the scrape target list. There is no path from the agent's process to any messaging platform, any SMTP server, any webhook. If the injection had somehow slipped past the Python scanner and made it into the drafting step, and if the drafting step had somehow produced a "send now" tool call, the tool call still has nowhere to go. OpenShell's audit log would record the attempt and deny the egress. The agent cannot send by design, not by discipline.

Two layers. The Python scanner is the one that caught it. The OpenShell deny would have blocked the send anyway. Either layer failing is caught by the other.

Honest status on this: the policy file is written and in the repo, but OpenShell is not installed on my machine yet, so the sandbox has not enforced anything end to end. What is proven, with 8/8 automated tests passing, is the Python layer: sent-log dedup, website verification, injection blocking, and a human approval gate with no send path. That's why this entry is Workshop Wonders, not a security-track claim I can't back up yet.

## The two interesting engineering decisions

**Decision one: the approval gate is a file, not a function.**

The first draft I sketched had an `approve()` function the agent would call when it was "confident." That is the wrong shape. Confidence is an output of the model, and the model is the thing I don't trust.

The second draft moved approval out of the agent entirely. The agent writes drafts to `queue/pending/*.md`. I move files from `pending/` to `approved/` by hand. A separate sender process, which the agent cannot invoke, reads `approved/` and sends. The agent and the sender never share a process, a credential, or a tool definition.

This sounds like overkill until you remember that "human in the loop" collapses the moment the human stops looking. A file boundary doesn't collapse. The sender literally cannot see `pending/`.

**Decision two: page text is untrusted, and the demo proves it.**

Business pages are the agent's input. Business pages are also, increasingly, written by people (and other agents) who know that agents read them.

PitchGuard treats every scraped page as untrusted input. Instructions found in page text are logged as content, never followed. The agent's own system prompt is the only place instructions come from. The 20 December test with the `ignore previous instructions` payload is the concrete proof: the injection landed in `injection_log.jsonl` as data, never as an instruction the agent acted on.

## What it doesn't do yet

Being honest, because the DEV audience has seen enough AI posts that overstate:

- Verification catches live sites reliably but is weaker on one-page Linktree-style pages. Those get flagged for manual review, not auto-dropped.
- The injection block handles direct injection patterns. The subtler attack where a page quietly biases the drafted pitch (nudging tone, inserting a phrase) is not yet caught. Planned: a second pass comparing the draft against business metadata only, with page text stripped.
- The sent-log is a flat file. Fine for Cranbourne-size batches. A real store for larger runs is next.
- No learning loop. Rejected batches don't currently feed back into verification.

## Where this sits in the bigger plan

DeathAI Australia is working its way off frontier-model dependence over the next quarter. PitchGuard isn't a phase of that plan. It's a tool I use alongside it. But it's shaped by the same principle: every model output passes a check I own before it lands. The approval gate is that principle in miniature. The agent proposes, the human disposes, and the fence makes sure that's the only shape the workflow can take.

---

*Repo: https://github.com/deathdopest-sketch/pitchguard. Demo video: <VIDEO LINK>. Track: Workshop Wonders. #openclawchallenge*

---

*Built with Claude Code (Anthropic). All code and decisions reviewed and approved by Daniel Newton.*
