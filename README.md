# Aamir's job hunt agent

Every day at 9:00 AM India time, this emails me one digest of new product and UX designer roles, and updates a web page with the past week of roles: https://imdaamir.github.io/job-hunt-agent/

## Where it looks

1. **My target list** (`companies.csv`, about 320 companies from my master sheet). It checks each company's public job board on Greenhouse, Lever, Ashby and SmartRecruiters. Big companies with their own career sites (Google, Microsoft and others) are not covered by this part.
2. **Google Jobs** (optional). Turns on when a `SERPAPI_KEY` secret is added; the free SerpApi plan is enough for the two searches a day it runs.
3. **LinkedIn and Naukri alert emails** already in my Gmail. Set up job alerts on both sites and the digest picks them up.

## Repeats and applied jobs

- The same job from different sites (company board, Google Jobs, LinkedIn, Naukri) shows once, with "also on" listing the other sites.
- The agent keeps a list of jobs it has already shown (`seen.json` on the page). The email only carries jobs it hasn't shown before. The page keeps the past week, and the green New tag marks jobs first found today.
- Each card has **Applied** and **Skip** buttons at the bottom left. Marked jobs move to their own section and drop out of the Top 10. The filter icon at the top right shows All, Not applied, Applied or Skipped. These marks are saved in that browser only.

## What counts as a match

The digest and the page open with a **Top 10 for you**, ranked by how fresh the post is, then dream companies, Bengaluru, and B2B or AI work.


- Titles: product designer, UX designer, UI/UX designer, interaction designer, experience designer, including senior roles.
- Dropped: lead, principal, staff, manager, director, head, intern, and graphic, motion, brand or other non-product design roles.
- Experience: 1 to 4 years. "2-4", "3-5" and "4+" pass; "4-6", "5+" and "8+" are dropped. Senior titles are kept when the years fit. LinkedIn alert emails don't show years, so those roles are marked "years not checked" and ranked lower.
- Location: Bengaluru first, then the rest of India, then the Gulf. Roles elsewhere in the world only for companies on the "Rest of the world" tab.
- Only roles posted since the last daily run.

## Secrets (Settings > Secrets and variables > Actions)

| Name | What it is |
| --- | --- |
| `GMAIL_ADDRESS` | My Gmail address |
| `GMAIL_APP_PASSWORD` | The 16-letter Gmail app password |
| `TO_EMAIL` | Optional: send the digest somewhere else |
| `SERPAPI_KEY` | Optional: turns on the Google Jobs search |

## Running it now

Actions tab > Daily job digest > Run workflow. "How many days back" can be raised (for example 7) to see a week of roles. "Test run" set to yes shows the results in the log without emailing.

## Changing the list

Edit `companies.csv` (company, tier, region, location).
