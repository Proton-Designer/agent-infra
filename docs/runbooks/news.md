# AI news: three feeds

Once an hour the hub reads free public sources, once a morning (after 6 AM) Haiku chooses at most five stories for each feed. Code:
`hub/news/`. Sources: `hub/news/feeds.py`. On and off: the News drawer on Home.

| Feed | Key | What belongs in it | Sources |
|---|---|---|---|
| Advancements | `new` | releases and discoveries as their makers first describe them | makers' own posts, new models, papers, release notes, official notices |
| Hype | `talk` | the extreme, possibly dystopian side: what is claimed, not what is proven | newspapers, busy Hacker News threads, the AI Incident Database |
| Quiet signal | `quiet` | what hardly anybody noticed | papers, official notices, release notes, people who read closely, Hacker News posts with few points |

- **Three choosers.** Each feed has its own sources, its own instruction and its own question. One that gets no answer is asked again
  half an hour later, alone.
- **One story, one feed.** Feeds are filled in the order of the table. What one took (today, or in any feed in the three days before)
  is left out of the next by comparing words (`hub/news/same.py`), named to the next chooser, and checked again in its answer.
  Two headlines for one story that share hardly a word can still slip through if Haiku does not notice.
- **Quiet is measured.** Where a source counts points, a story is quiet when it has few of them a day or more after it came out (under 80
  on Hacker News, 30 for a paper, 50 for a model). One that many discuss later belongs to hype. The other quiet sources count nothing:
  there only the source itself speaks for it.
- **Why it is there.** Each story carries what put it on the list ("first-hand", "in the press", "many discuss it: 300 points after
  2 days", "hardly noticed: 25 points after 2 days").
- **How sure** (quiet signal only). *Confirmed* = said by who did it, or an official record; the hub allows it only for such sources.
  *Reported* = told by somebody else. *Speculation* = a forecast, an opinion or a plan.
- **Slow days.** With little news of the last 40 hours a feed may take what is up to 7 days old and was never shown.
- **Where it shows.** The drawer; the two moving lines on Home and the phone's list, which begin with the first of each feed; the morning message, one line a feed.
- **X** is not read: its API is paid. Its place is marked in `SOURCES`.

## Try it on past days

`uv run python scripts/news_try.py --days 3 --account "$HOME/.claude"` reads today's feeds, goes back three mornings and prints what each
feed would have shown. It uses a database of its own. `--by-hand <folder>` writes the questions to files and reads the answers from there.

## The try of 2027-01-02

Real headlines of three days; 43 of 45 dated sources answered (GitHub's release pages are closed to the machine it ran on).
**Haiku was not asked**: that machine has no Claude sign-in, so the builder's own model answered the same nine questions in its place. What
Haiku chooses will differ. Points are those of the day of the try.

| Morning | Advancements | Hype | Quiet signal |
|---|---|---|---|
| 31 December | 5 | 5 | 5 |
| 1 January | 5 | 5 | 5 |
| 2 January | 4 | 5 | 5 |

No story stood in two feeds. Inside one feed one did stand twice (a maker's app named once by its own name and once by the maker's):
the word check cannot see that, so the chooser has to.
