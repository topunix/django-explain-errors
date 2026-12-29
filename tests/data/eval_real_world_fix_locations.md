top_k: 3. Candidates recorded per call: 2. "recall miss" means "not among those recorded candidates".

## Totals

A pair is one RAG-on call and one expected fix location.

| State | Calls, chunk level | Pairs, chunk level | Calls, file level | Pairs, file level |
| --- | --- | --- | --- | --- |
| retrieved | 0 | 0 | 1 | 1 |
| dropped by dedup | 0 | 0 | 0 | 0 |
| ranking miss | 1 | 1 | 0 | 1 |
| recall miss | 0 | 1 | 0 | 0 |
| no record | 1 | 2 | 1 | 2 |

## By location, chunk level

| Fixture | Location | Group | RAG-on calls | retrieved | dropped by dedup | ranking miss | recall miss | no record | best rank |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| acme_no_orders | src/shop/views.py:latest_order | fix_in_traceback | 2 | 0 | 0 | 1 | 0 | 1 | 4 |
| acme_no_orders | src/shop/models.py:Order.total | fix_in_traceback | 2 | 0 | 0 | 0 | 1 | 1 |  |
