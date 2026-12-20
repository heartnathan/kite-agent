---
name: research-report
description: Use when you need to research a topic online and turn it into a sourced research report (a Markdown file)
---

# Research report workflow

1. Start with `todo_write` to lay out the plan: clarify the question → search → read sources → write → review.
2. Use `search_web` to find 3–6 credible sources (official sites, major media, papers); don't rely on a single source.
3. Read each source with `web_fetch` and note the key facts, figures and dates.
4. Write the report in Markdown, in the user's language:
   - `# Title`
   - `## Summary`: three to five key points
   - `## Details`: organized by topic, with the source number after each fact, e.g. [1]
   - `## Sources`: number, title, URL
5. If a workspace is available, save it with `write_file` as `reports/<topic>.md` and include the download link in your reply.
6. When sources contradict each other, state the differences explicitly instead of picking one as the conclusion yourself.
