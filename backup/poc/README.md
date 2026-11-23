# Car Finder

Car Finder searches live car listings or a local JSON file using the same `CarListing`, `SearchCriteria`, and matching code. Make, model, year, budget, mileage, and other filters come from the search request; no particular car is built into the search logic.

## Setup

Python 3.14 and [uv](https://docs.astral.sh/uv/) are required. For live search or natural-language input, set `OPENAI_API_KEY` in your environment. Live search uses the OpenAI Responses API with web search. A local file search with explicit criteria does not need an API key.

## Search

Describe what you want and answer any questions about missing required criteria:

```sh
uv run car-finder --query "Find a foreign-used automatic Toyota Camry from 2018 to 2022, up to 15 million naira and 80,000 km"
```

You can also run `uv run car-finder` and enter the description when prompted. The search asks for make, model, minimum and maximum year, maximum price in naira, and maximum mileage in kilometres. Minimum price, condition, transmission, and acceptable alternative model names are optional.

To provide criteria directly, for example:

```sh
uv run car-finder \
  --make Mercedes-Benz --model "GLE 450" \
  --model-alias "GLE 450 4MATIC" \
  --min-year 2021 --max-year 2025 \
  --min-price-ngn 50000000 --max-price-ngn 93000000 \
  --max-mileage-km 100000 \
  --condition "foreign used" --transmission automatic
```

Matching ignores case, spaces and punctuation, but model variants must otherwise match exactly. A listing's model or its separate trim can match the requested model. Use `--model-alias` more than once to accept additional model names. Live searches use `jiji.ng` and `cars.ng` by default; use `--domain example.com` (repeatable) to search different domains. `--limit` changes the number of confirmed matches displayed. The ranking balances lower price, newer year, and lower mileage equally against the range of results; it is a guide rather than a valuation.

A live candidate must have a URL on the requested domain that was cited or consulted by web search. A consulted page without an inline citation appears under **Needs verification**, as do candidates with missing or conflicting required details. Candidates that conflict with the criteria are excluded. The command reports how many candidates the search returned and how many lacked source evidence; if none match, it also reports which filters excluded candidates. If a site fails, the command reports it and still shows results from any sites that succeeded. Search results and citations do not guarantee that a listing is accurate or still available, so check the listing before acting.

### Search a local file

```sh
uv run car-finder --source file --file data/listings.json \
  --make Mercedes-Benz --model "GLE 450" \
  --min-year 2021 --max-year 2025 \
  --max-price-ngn 93000000 --max-mileage-km 100000
```

`data/listings.json` is fictional sample data, not live listings. A file contains a JSON array of listing objects with `make`, `model`, `year`, `price_ngn`, `mileage_km`, and optionally `trim`, `source_url`, `condition`, and `transmission`. Unknown values may be `null` or omitted. If a search requires an unknown field, the listing needs verification.

The old `first_model_call.py` prototype has been replaced by the unified command above. `uv run python -m car_finder` and the earlier `uv run python -m car_finder.live_search` entry point also run the unified command.

## Code layout

- `models.py`: listings and validated search criteria.
- `matching.py` and `search.py`: one set of matching rules and search results for every source.
- `live_search.py` and `file_source.py`: retrieve and convert data into listings.
- `assistant.py`: converts a natural-language request into search criteria, asking for missing details.
- `cli.py`: ties the pieces together.

For programmatic searches, pass the source's listings explicitly to `search_listings(criteria, listings)`; it no longer silently searches a second, hardcoded set of example cars.

## Tests

```sh
uv run python -m unittest discover -s tests -v
```

The tests mock the OpenAI API and do not require a network connection.
