<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="mailtriage/static/logo-dark.svg">
    <img src="mailtriage/static/logo-light.svg" alt="MailTriage Pro" height="64">
  </picture>
</p>

[![CI](https://github.com/Srabon444/mailtriage-pro/actions/workflows/ci.yml/badge.svg?branch=dev)](https://github.com/Srabon444/mailtriage-pro/actions/workflows/ci.yml)

## About

MailTriage Pro reads a bank's support inbox and answers routine emails by itself, day and night, holidays included.
Two layers vote on every email: a **keyword layer** and a **semantic similarity layer** (sentence-transformers
`all-mpnet-base-v2`), so one covers for the other when it misreads. When they agree, the customer gets the right
reply and document. When they do not, a small local LLM may choose between their two candidates, or a person
decides. Anything that looks like a complaint goes to a person.

[![Walkthrough: 14 demo emails triaged, a review, the evaluation (1:17)](site/media/walkthrough-preview.gif)](https://srabon444.github.io/mailtriage-pro/#walkthrough)

<p align="center"><a href="https://srabon444.github.io/mailtriage-pro/#walkthrough">▶ Watch the walkthrough</a> · <a href="site/media/walkthrough.mp4">MP4 in this repo</a></p>

| | |
| --- | --- |
| [**System design**](https://srabon444.github.io/mailtriage-pro/) | Architecture, decision flow, database design and evaluation |
| [**Rules**](mailtriage/rules.toml) | Categories, keywords, examples, reply templates and documents in one file |
| [**License**](LICENSE) | MIT |

## How the AI works

| Model | Job | Why this choice |
| --- | --- | --- |
| **all-mpnet-base-v2** · sentence-transformers, 768-dim | Embeds every email and finds the closest labelled examples by cosine similarity | Reads paraphrases, typos and Bangla mixed with English; about 60 ms on a CPU; no GPU and no training run |
| **Qwen2.5 1.5B** · Ollama or vLLM, optional | Breaks ties only when the two layers disagree (13% of test emails) | Temperature 0 and a JSON schema that allows only the two candidates or `none`, so it can choose but never invent |

What it deliberately does not do:

- **No cloud AI.** Every model runs on the same machine; the embedding model ships inside the Docker image and loads
  offline, so customer email never leaves the server.
- **No generated replies.** Models only pick a category. The customer always gets an approved template and document,
  so a model cannot write a word the customer reads.
- **No fine-tuning.** It learns from examples: a reviewer's correction becomes a new example, live on the next poll.
- **No unmeasured claims.** Each layer is scored on its own on a held-out test set ([Evaluation](#evaluation)).

## Screenshots

<table>
  <tr>
    <td width="50%"><img src="screenshots/inbox.png" alt="Inbox"><br><sub>Inbox: who decided each email and what happened</sub></td>
    <td width="50%"><img src="screenshots/email-both-layers.png" alt="Decision evidence"><br><sub>Evidence: matched phrases, nearest examples, the reply sent</sub></td>
  </tr>
  <tr>
    <td><img src="screenshots/email-complaint.png" alt="Complaint"><br><sub>Complaints go to a person; the customer gets an acknowledgement</sub></td>
    <td><img src="screenshots/review.png" alt="Review queue"><br><sub>Review queue for anything uncertain</sub></td>
  </tr>
  <tr>
    <td><img src="screenshots/eval.png" alt="Evaluation"><br><sub>Evaluation on a held-out test set</sub></td>
    <td><img src="screenshots/stats.png" alt="Stats"><br><sub>Auto-handled rate and staff time saved</sub></td>
  </tr>
</table>

## Highlights

- **Two layers, one decision.** Keywords are fast and explainable; embeddings catch typos, paraphrases and Bangla
  mixed with English. Fusion rules decide when one layer alone is enough.
- **Measured, not guessed.** Thresholds are tuned on a dev set for the most coverage while the 95% lower bound of
  precision stays at or above 90%, then reported on a separate test set.
- **Safe by default.** Loop guards, sender authentication checks, per-sender throttling, a crash-safe send
  (never twice), masked card numbers and codes, CSRF and CSP. The LLM only chooses between two real candidates
  and never sees spam the semantic layer marked out of scope.
- **Learns from reviewers.** A reviewer's correction becomes a new example and the worker reloads it.

## Evaluation

Test set: 90 emails the thresholds never saw.

| Strategy | Auto-reply precision (95% CI) | Coverage | Wrong auto replies | Complaints to a person |
| --- | --- | --- | --- | --- |
| Keyword only | 95.8% (80–99%) | 26.7% | 1 | 15 / 15 |
| Semantic only | 88.5% (77–95%) | 57.8% | 6 | 12 / 15 |
| **Fused (keyword + semantic)** | **90.4% (79–96%)** | **57.8%** | 5 | 14 / 15 |
| Fused + LLM tie-break | 88.7% (78–94%) | 68.9% | 7 | 14 / 15 |

Fusion more than doubles keyword coverage and keeps precision near 90%. The LLM (qwen2.5:1.5b, asked for 13% of
emails) adds eleven points of coverage but two more wrong replies, so it is off by default. On a laptop CPU the
keyword layer takes 0.1 ms, the semantic layer about 60 ms and one LLM call 10 to 30 s, depending on load.

All emails are synthetic and written for a fictional bank; the numbers show the method, not a production result.

## Stack

Python 3.12 · sentence-transformers · FastAPI · Jinja2 · SQLite · Ollama or vLLM · Docker Compose · GreenMail ·
pytest · GitHub Actions

**Tests:** unit tests for every layer and the worker, plus an end-to-end test against a real mail server, run in
GitHub Actions on every pull request.

## Run it locally

```bash
cp .env.example .env
docker compose up -d --build
docker compose exec web python -m mailtriage.demo
```

The last line sends the 14 demo emails. To add the LLM tie-break, start with
`LLM_URL=http://ollama:11434 docker compose --profile llm up -d --build` instead.

Open <http://localhost:8000> and sign in with `ADMIN_USER` / `ADMIN_PASSWORD` from `.env`.

## License

[MIT](LICENSE) © 2026 Md Ashraful Islam
