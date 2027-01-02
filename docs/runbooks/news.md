# AI news: three feeds

Once an hour the hub reads free public sources, once a morning (after 6 AM) Haiku chooses up to five stories for each feed. Code:
`hub/news/`. Sources: `hub/news/feeds.py`. On and off: the News drawer on Home.

| Feed | Key | What belongs in it | Sources |
|---|---|---|---|
| Advancements | `new` | releases and discoveries as their makers first describe them | makers' own posts, new models, papers, release notes, official notices |
| Hype | `talk` | the extreme, possibly dystopian side: what is claimed, not what is proven | newspapers, busy Hacker News threads, the AI Incident Database |
| Quiet signal | `quiet` | what hardly anybody noticed | papers, official notices, release notes, people who read closely, Hacker News posts with few points |

- **Three choosers.** Each feed has its own sources, its own instruction and its own question. One that gets no answer stops none of the
  others and is asked again half an hour later, alone.
- **Five is the most, not the goal.** A feed holds only what fits it; one with nothing says "Nothing worth it today". Advancements come in the
  order: what people can use or pay for, then discoveries, at most two papers; the bare name of an uploaded model is none.
- **One story, one feed.** The same address is the same story. Everything else the chooser decides: it is told what the other feeds and the
  three days before have, and names the other items that tell the same event as its choice; the hub drops those. Words are not compared:
  two headlines can share most of them and be two stories.
- **Quiet is measured.** Where a source counts points, a story is quiet when it has few of them a day or more after it came out (under 80
  on Hacker News, 30 for a paper, 50 for a model). One that many discuss later belongs to hype. The other quiet sources count nothing:
  there only the source itself speaks for it.
- **Why it is there.** Each story carries what put it on the list ("first-hand", "in the press", "many discuss it: 300 points after
  2 days", "hardly noticed: 25 points after 2 days").
- **How sure** (quiet signal only). *Confirmed* = said by who did it, or an official record; the hub allows it only for such sources.
  *Reported* = told by somebody else. *Speculation* = a forecast, an opinion or a plan.
- **Slow days.** With little news of the last 40 hours a feed may take what is up to 7 days old and was never shown.
- **Where it shows.** The drawer; the two moving lines on Home and the phone's list, which begin with the first of each feed; the morning message, one line: the top story
  and the way to the three feeds.
- **A story can become a task.** Each chosen story is an item of the source "News" on the board (`hub/news/items.py`). It is made closed: no
  owner, no reminder, no notice, gone after 30 days. "Make a task" in the drawer opens New task with the line filled in; the headline and
  the link go along, marked as outside words. One story gives one task until that is taken back. Mail, calendar, chats and Sorting have no
  part in this.
- **X** is not read: its API is paid. Its place is marked in `SOURCES`.

## Try it on past days

`uv run python scripts/news_try.py --days 3 --account "$HOME/.claude"` reads today's feeds, goes back three mornings and prints what each
feed would have shown. It uses a database of its own. `--by-hand <folder>` writes the questions to files and reads the answers from there.

## The first run with Haiku (2 January 2027)

Three past mornings, all 45 dated sources answered, no story twice. Hype was right. Advancements were mostly papers and names of uploads, and
quiet signal was filled up to its five; both instructions were changed after that run. `--days 3` shows what they give now.
