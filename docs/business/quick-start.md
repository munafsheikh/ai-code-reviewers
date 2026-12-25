# Quick start for business teams

You don't need to be technical to read this page. It explains what you get, what has to be done,
who does it and how.

## In one minute

- **What it is:** an automatic check that reads every software change before it goes live.
- **What it does:** it points out mistakes and security risks, then says *go* or *stop*.
- **Why it's different:** it runs on your own computers. Your code is not sent to an AI company.
- **What it costs:** the software is free, with an MIT license. You provide a computer to run it on
  and some of your developers' time.

```mermaid
flowchart TB
  a[A developer makes a change] --> b[The reviewer checks it]
  b --> c{Serious problem?}
  c -->|no| d[The team can approve it]
  c -->|yes| e[It goes back to be fixed]
  e --> b
```

## What you get

| You get | What it means for you |
|---|---|
| A check on every change | The same standard for everyone, including on busy days |
| A clear verdict | Pass, warn or blocked, with the reason and how to fix it |
| Privacy you can test | One command shows that code cannot leave the machine |
| Your own rules | The check can learn what matters to your business, such as how money is handled |
| A record | Each review can be saved as a report, for audits or trends |

## What you don't get

- **It does not replace your people.** A person should still approve each change.
- **It does not find everything.** A pass means it found nothing serious, not that the change is
  perfect.
- **It can be wrong.** Findings marked *hypothesis* need a person to judge them.
- **The AI part is still being proven.** So far, tests have not shown that the AI model finds
  problems the fixed rules miss. Judge it on your own trial, not on a promise.
- **It does not fix the code.** It explains the problem, and your developers fix it.

## What needs to be done

| Step | Who | What to do | Done when |
|---|---|---|---|
| 1. Decide | You | Pick one project and one owner | Both have a name |
| 2. Try it | A developer | Review one real change, following [steps 1 and 2 of Getting started](../usage/getting-started.md) | You have seen a report |
| 3. Check privacy | IT or security | Run the [privacy test](../usage/privacy.md) | It says `RESULT: PASS` |
| 4. Switch it on | A developer | Add it to [your pull requests](../usage/getting-started.md#step-6-gate-pull-requests-in-ci) | Each change gets a report |
| 5. Learn | The team | Read the reports, without blocking anyone yet | You know which findings help |
| 6. Enforce | You and the team | Make the check required before a change is approved | A blocked change cannot go live |

Step 4 has ready-made setups for GitHub, GitLab and Azure DevOps. Only the GitHub one is tested
automatically, so try the others on a test project first.

## How to start today

Send this to your development lead:

```text
I'd like us to try ai-code-reviewers on one project.
It checks each code change on our own machines, and it's free.

Please could you:
1. Follow steps 1 and 2 of the Getting started guide on one recent change.
2. Send me the report, and tell me which findings were useful.
3. Tell me what we would need to run it on every change.

Guide: https://munafsheikh.github.io/ai-code-reviewers/usage/getting-started/
```

## Four decisions only you can make

| Decision | Our suggestion | If you choose differently |
|---|---|---|
| Where do we start? | One active project | Starting everywhere gives you more reports than people can read |
| When does it stop a change? | After a trial period, for serious findings | Blocking from day one can slow the team down before it trusts the tool |
| Who can allow an exception? | One named owner, always with an end date | Without an owner, exceptions tend to become permanent |
| Where does it run? | On computers you control | On a hosted service such as GitHub's, your code is already on their machines |

## How to read a report

| Verdict | What it means | What to do |
|---|---|---|
| Pass | Nothing to report | Carry on with your normal approval |
| Warn | Small problems only | Fix them when it suits you |
| Blocked | At least one serious problem, or a file nobody checked | Fix it, or ask the owner for an exception |
| Error | The review could not run | Ask a developer to look. This is not a pass |

You may also see:

- **`degraded`**: the AI model was unavailable, so only the fixed rules were used.
- **Verified** or **hypothesis**: a precise rule matched, or a person should check it.

## Questions to ask after the trial

1. Which findings would have caused a real problem?
2. How many were false alarms?
3. How long does a review add to each change?
4. Do we have rules of our own to add?

If the useful findings outweigh the false alarms, move on to step 6. If they don't, ask your
developers to [adjust the setup](../usage/customize.md) and try again.

## Words you will hear

| Word | Meaning |
|---|---|
| Pull request | A proposed change, waiting for approval |
| Docker | The program that runs the reviewer in a sealed box |
| Local model | An AI model that runs on your own computer |
| Rule | A fixed check that always gives the same answer |
| Policy | The settings that decide what blocks a change |
| Baseline | The list of accepted exceptions, each with an owner and an end date |
| CI | The system that runs checks automatically on every change |
