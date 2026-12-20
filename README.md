# Board Game Stock Alert

Emails you when a board game is **in stock** at a Canadian online store. Pre-orders and backorders never trigger an email.

Each listing emails once at a given price: you hear about it the first time it's in stock at that store, and again only if its in-stock price changes. If a store has several listings that match a game (say a booster box and a playmat from the same set), each one is shown on the web page and emailed on its own. (The last emailed prices are kept in `state.json` under `notified`.)

You don't need product links. Give it a title (publisher optional) and it searches every store's catalogue, so it catches a game as soon as a store lists it. 

## The web page

**https://sleevan.github.io/board-game-stock-alert/**

- Add a game by title. Its publisher is looked up on Board Game Bliss automatically.
- See, per game, which stores have it in stock, sold out, or on pre-order, with links and prices.
- Add a link to a listing the search missed: open the game and choose **Add a link**.
- Stop watching a game.
- Start a check right away with **Check now**.
- Switch stores on or off, remove them, and see which couldn't be checked (the Stores section opens when you click its heading).

Saving changes needs a GitHub token, set up once per browser under **GitHub access** on the page. Make it a fine-grained token with access to only this repository, and these permissions: **Contents: Read and write** and **Actions: Read and write**. The token stays in that browser; it's never stored in the repo.

## How titles are matched

- **Titles in quotation marks** (e.g. `"Root"`): exact title only. A listing counts only if its title is exactly the game, ignoring capitalization, punctuation, anything in brackets, language tags and pre-order tags. Expansions and other titles that merely contain it are left out, and there are no confirmation prompts. In `config.json` this is saved as `"exact": true`.
- **Excluding words:** put `-` in front of a word to drop listings containing it (or a word starting with it, so `-coin` also drops "Coins"), e.g. `Kingdom Come: Deliverance -Metal`. Use quotes for a phrase (`-"Metal Coins"`), add as many as you like, and combine with quotes (`"Root" -Riverfolk`). Hyphens inside titles like "X-Wing" aren't affected. Saved in `config.json` as `"exclude": [...]`.

- **Titles of 5 or more characters:** any listing that contains the whole title (as whole words) counts, ignoring capitalization, punctuation and anything in brackets, so "YINSH (New Edition)" counts for *Yinsh*. "Blood Rage: Valhalla (EN)" and "Blood Rage: Valhalla – Road to Helheim" both count for *Blood Rage: Valhalla*. A listing with the title's words in order but a few extra words between them ("Sorcery: Contested Realm - Gothic Booster Box" for *Sorcery Gothic*) appears under **Is this the same game?** for you to confirm: up to 3 extra words for two-word titles, 2 for longer ones.
- **Titles of 4 characters or fewer** (like *ito* or *Root*): only exact titles count, ignoring anything in brackets, language tags, pre-order tags and "Board Game". Close titles ("Yuui ito", edition wording) appear on the web page under **Is this the same game?** for you to confirm or ignore; titles mostly made of other words are skipped.
- Titles you ignore on the web page stay ignored for that game. Hover over a listing and click its **×** to remove just that store's listing; it's saved under `"hidden"` for the game.
- Video-game and accessory listings are skipped: any title containing **xbox**, **switch**, **ps4**, **ps5**, **playstation**, **insert(s)**, **folded space** or **expansion(s)** as whole words (unless your watched title uses that word itself). Change the list under `exclude_title_words` in `config.json`.

## Stores

The store list comes from [Board Game Oracle's Canadian stores](https://www.boardgameoracle.com/en-CA/store), plus Black Knight Games, Catcha Card Gaming, Hobby Stop TCG and Invasion Comics. They live in `config.json` under `"stores"`. Each store has a `platform` that says how its catalogue is searched:

| Platform | How it's read | Stores |
|---|---|---|
| `shopify` | store search data | 34, incl. Board Game Bliss, 401 Games, Game Shack, Le Roi des Cartes |
| `woocommerce` | WooCommerce product data | Across The Board, Arctic Board Games, Tadenac Games |
| `woocommerce_html` | WooCommerce search page | F.G. Bradley's |
| `lightspeed` | Lightspeed search data | Boutique La Revanche, Owls Hollow |
| `crystalcommerce` | search page | Game Keeper Online, The Connection |
| `magento` | search page | Le Valet d'Coeur |
| `shift4shop` | search page | J&J Cards & Collectibles |
| `opencart` | search page | Board Games N More |
| `odoo` | shop search page | Toys On Fire |
| `square` | Square Online product data | Pe Metawe Games, Victory Pints |
| `sitemap` | sitemap + product pages | Mission: Fun & Games |
| `greatboardgames` | search page | Great Boardgames |

Seven stores can't be searched automatically. Amazon, Imaginaire, Amazing Stories and Geek Stop Games block automated checks. Magic Stronghold's catalogue only answers its own website. Les Jeux Grillons Givrés' site isn't working, and Meeples and Milkshakes' online store is offline. Each has a `note`, and the web page lists them. Samko and Miko has closed and was removed.

To switch a store off, use its switch on the web page (or add `"enabled": false`).

To add a store, add a link to one of its products to any game (see below), or add `{ "name": "Store Name", "url": "https://store.ca", "platform": "shopify" }`.

To confirm every store's search is working, run the **Test store searches** workflow in the Actions tab. It searches every store for a common game (Catan by default) and sends no email. Results are saved to `store-verify.json`.

## Adding a listing the search missed

Open a game on the web page, choose **Add a link**, and paste the address of its page at the store. A check starts right away, and from then on the link is checked every time, with the same rules: you're emailed when it's in stock, and pre-orders never count.

- If the store isn't on the store list, the check adds it, and every game you watch is searched for there from then on. If the store can't be searched (it blocks automated checks, or runs shop software this doesn't know), it's listed with a note and only your links there are checked.
- A store added this way has no shipping rate; add a `"shipping"` line in `config.json` if you want one shown. If you remove the store, it stays removed, unless you add another link there.
- Links at a store you've switched off aren't checked.
- The title isn't compared with the game's, so it works for listings under a different name or misspelled. Excluded words, publisher and removed listings don't apply to a link either.
- If the search later finds the same page, it's shown and emailed once, not twice.
- On Shopify stores, keep `?variant=…` in the link to watch one version (such as the English edition) only.
- Hover over the listing and click its **×** to remove the link.
- If a link shows **Check failed**, the reason is beside it. Some stores (Amazon, Imaginaire, Amazing Stories, Geek Stop Games) block automated checks, so links there may not work.

Links are saved in `config.json` under the game: `"urls": [{ "url": "https://store.ca/products/the-game" }]`. For a page whose stock can't be read, an entry under the top-level `"product_urls"` can name the wording to look for with `"in_stock_text"` or `"out_of_stock_text"`.

## Shipping

Each store in `config.json` has a `shipping` line: its published standard shipping rate to the region in `shipping_region` (Ontario). The web page shows a truck icon after each price; hover over it (or tap it) to see the rate. Alert emails show it after the price, as `$95.00 | $9.95 shipping (free over $175)`. Stores that don't publish a flat rate show `No Flat Rate`. These were taken from each store's shipping policy on October 29, 2026, and won't update by themselves if a store changes its rates.

## Email setup (Gmail)

1. Turn on 2-Step Verification for your Google account.
2. Create an App Password at https://myaccount.google.com/apppasswords.
3. In the repo: **Settings → Secrets and variables → Actions → New repository secret**, add:

| Secret | Value |
|---|---|
| `SMTP_USER` | the Gmail address that sends the alert |
| `SMTP_PASSWORD` | that account's App Password |
| `EMAIL_TO` | where alerts go (defaults to `SMTP_USER`) |
| `SMTP_HOST` / `SMTP_PORT` | optional; default `smtp.gmail.com` / `465` |

To test: Actions tab → **Board game stock check** → **Run workflow** → tick **Just send a test email**.

## Publisher lookup (Board Game Bliss)

When a game is added without a publisher, the next check looks the title up on Board Game Bliss and saves the publisher from its listing. If Bliss doesn't list the game yet, it tries again every 24 hours. A publisher found this way is shown on the web page but doesn't filter listings, since stores often record a distributor instead. A publisher you type in yourself does filter.

## Reliable 30-minute checks (cron-job.org)

GitHub runs free scheduled workflows on a best-effort basis and often delays or skips them for hours. For dependable checks, a free [cron-job.org](https://cron-job.org) job starts the check every 30 minutes, the same way the web page's **Check now** button does:

1. Create a fine-grained token at https://github.com/settings/personal-access-tokens/new: only the `board-game-stock-alert` repository, permission **Actions: Read and write**.
2. On cron-job.org, create a job:
   - URL: `https://api.github.com/repos/sleevan/board-game-stock-alert/actions/workflows/stock-check.yml/dispatches`
   - Schedule: every 30 minutes
   - Request method: `POST`
   - Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `Content-Type: application/json`
   - Request body: `{"ref":"main"}`
   - Turn on failure notifications. Success is HTTP 204.
3. When the token expires, make a new one and paste it into the Authorization header.

The web page also starts a check by itself when it's opened and the results are more than 30 minutes old (using the token saved in that browser).

## How it runs

The **Board game stock check** workflow is scheduled every 30 minutes on GitHub Actions (best effort, see above). It searches every store for every watched game, emails you about anything that came into stock, and saves results to `state.json`, which the web page reads.

Shopify limits how often one visitor can search the stores it hosts, so scheduled checks go easy on them: two Shopify searches at a time, spaced out, waiting and retrying when a store says "too many requests", for up to 45 minutes per check. **Check now** runs a quicker check that gives up on those stores sooner (they keep their last result). 401 Games is searched through its Fast Simon search, which isn't rate-limited.

GitHub pauses scheduled workflows in repos with no activity for 60 days. The results commits usually count as activity, but if you get a "workflow disabled" email, re-enable it in the Actions tab.

## Running it on your own computer

Requires Python 3.9+. Copy `.env.example` to `.env` and fill it in.

| Command | What it does |
|---|---|
| `python stock_alert.py add "Title" --publisher "Publisher"` | Watch a game |
| `python stock_alert.py remove "Title"` | Stop watching |
| `python stock_alert.py add-url "Title" https://…` | Add a link the search missed (`remove-url` removes it) |
| `python stock_alert.py list` | Show games and stores |
| `python stock_alert.py` | Check once; email if something came into stock |
| `python stock_alert.py --dry-run` | Show what it finds; no email, nothing saved |
| `python stock_alert.py --loop 30` | Keep checking every 30 minutes |
| `python stock_alert.py --test-email` | Send a test email |
