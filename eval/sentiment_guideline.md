# Sentiment annotation guideline (article level)

Used for the in-house Turkish / English sets (`eval/sample_sentiment.py`) so they
are comparable with SADEmma 1.0 (mk, sq), which labels **whole news articles** on a
three-point scale.

## The question

> Reading the article as a whole, would a typical reader perceive it as
> **bad news**, **good news**, or **neither**?

Label the article, not individual sentences, and not the author's opinion of a
person or party. Fill `label` with one of:

| label | when |
|---|---|
| `neg` | The reported events or outcome are predominantly negative: crime, violence, conflict, disasters, accidents, deaths, scandals, corruption, economic decline, failures, protests against harm, sharp criticism or conflict between actors. |
| `pos` | Predominantly positive: achievements, agreements reached, recoveries, growth, awards, rescues, openings, successful outcomes, cooperation, help delivered. |
| `neutral` | Factual or procedural reporting without a clear good/bad valence (schedules, announcements, statistics without judgement, agendas), or balanced/mixed coverage where neither side dominates. |

## Rules

1. **Event valence counts.** Neutrally worded reporting of a deadly accident is `neg`.
2. **Mixed:** pick the valence that dominates the headline and lead; if genuinely
   balanced, `neutral`.
3. **Quotes:** an article that mostly reports one actor attacking another is `neg`
   (conflict), even if the quoted actor is upbeat about themselves.
4. **Do not label by entity.** "Opposition celebrates government's failure" is `neg`
   (a failure is reported), regardless of which side the annotator supports.
5. **Unusable rows** (not an article, paywall stub, wrong language): leave
   `label: null` and add `"note": "..."`; they are excluded from scoring.

## Agreement

Double-annotate at least 50 articles per language and report Cohen's κ alongside
the scores. Freeze this guideline before annotating; record changes here with a date.
