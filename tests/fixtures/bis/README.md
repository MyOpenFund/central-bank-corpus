# BIS fixtures (saved 2026-12-10 from www.bis.org)

Real pages from the Drupal site BIS moved to in 2026 (chantier R13), trimmed so the
repo does not carry 13 MB of sitemap:

| File | Source | Trim |
|---|---|---|
| `sitemap_index.xml` | `https://www.bis.org/sitemap.xml` | verbatim |
| `default_sitemap.xml` | `https://www.bis.org/default/sitemap.xml` | verbatim (index of `?page=1..4`) |
| `sitemap_page_excerpt.xml` | `https://www.bis.org/default/sitemap.xml?page=4` (2.5 MB) | 6 real `<url>` blocks kept: four 2026 speeches, one `/es/` variant, one speech dated before the floor |
| `sitemap_page_nonspeech_excerpt.xml` | `https://www.bis.org/default/sitemap.xml?page=1` (3.5 MB) | 2 real `<url>` blocks: the `/speeches/central-bank` listing page and a media release |
| `detail_20261208.html` | `https://www.bis.org/speeches/20261208-expanding-opportunity-through-islamic-finance` | real `<head>` + the two PDF button blocks of the body (re-saved 2026-12-10 for the button-block check) |
| `detail_20260730.html` | `https://www.bis.org/speeches/20260730-additional-monetary-policy-tools-reflections-and-new-framework` | same (button blocks re-saved 2026-12-10); a migrated speech (old `/review/r260701f`, re-dated by BIS) |
| `detail_20260915.html` | `https://www.bis.org/speeches/20260915-central-banks-on-chain` | real `<meta>`, button blocks (share scripts removed) and first paragraph; PDF button under another slug (`…-central-banks-chain.pdf`) |
| `detail_20260901.html` | `https://www.bis.org/speeches/20260901-everyday-work-inclusion` | same trim; no PDF button: the speech exists only as this page |
| `detail_20260928.html` | `https://www.bis.org/speeches/20260928-we-are-raising-policy-rate-dampen-inflation` | same trim + the link card to an annex (slides): no PDF button |
| `detail_20260907.html` | `https://www.bis.org/speeches/20260907-speech-launch-a-EUR2-commemorative-circulating-coin-mark-irelands-presidency-council-european-union` | same trim; capitals in the slug, no PDF button |
| `speech_page_footnotes.html` | `https://www.bis.org/speeches/20261019-supervisory-modernisation-after-silicon-valley-bank` (saved 2026-12-22, TASK-74.1) | real `<head>` `citation_*` metas and article; the speech text (`article div.text__component`) cut to its first 6 paragraphs and 3 footnotes; the site menu cut to its first 25 links; images re-pointed, SVGs and all scripts but one removed |
