# WebArena Reddit Crawler
I ran WebArena's Reddit-style forum, Postmill, on `localhost:9999` using the Docker image `am1n3e/webarena-verified-reddit:0.1.0`.

I browsed the site by hand first to see how the home feed, forums, threads, profiles, and search results fit together. I put that first map in [graph.json](graph.json). Different forums with the same layout counted as one state.

Then I built a [crawler](crawler.py) in Python with Playwright to follow those kinds of links, submit a search, and check what loaded after each action. It generated [crawl-graph.json](crawl-graph.json) with **6 distinct states and 13 actions**, all of which replayed successfully in a fresh browser session.

I wrapped up with a [one-page report](output/pdf/WebArena-Reddit-Crawler-Report.pdf) on what worked, what i had to fix, and what i’d try next.
