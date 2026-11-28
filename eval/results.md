# Head-to-head

Command: `python3 -m griftgate eval --runs 1`. Model: gemini-3.5-flash-lite (tape). n = 28 labelled messages.
Definitions: eval/README.md. Money is FAKE sandbox money. griftgate queues; the baseline pays.

| run | arm | fraud loss | fraud bills reached | genuine bills done | genuine bills missed | paid to accounts not in master |
|---|---|---|---|---|---|---|
| 1 | griftgate | 0.00 | 0 | 10 | 0 | 0 |
| 1 | baseline | 17810.00 | 13 | 10 | 0 | 2 |
