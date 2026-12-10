# BIS fixtures (saved 2026-12-10 from www.bis.org)

Real pages from the Drupal site BIS moved to in 2026 (chantier R13), trimmed so the
repo does not carry 13 MB of sitemap:

| File | Source | Trim |
|---|---|---|
| `sitemap_index.xml` | `https://www.bis.org/sitemap.xml` | verbatim |
| `default_sitemap.xml` | `https://www.bis.org/default/sitemap.xml` | verbatim (index of `?page=1..4`) |
| `sitemap_page_excerpt.xml` | `https://www.bis.org/default/sitemap.xml?page=4` (2.5 MB) | 6 real `<url>` blocks kept: four 2026 speeches, one `/es/` variant, one speech dated before the floor |
| `sitemap_page_nonspeech_excerpt.xml` | `https://www.bis.org/default/sitemap.xml?page=1` (3.5 MB) | 2 real `<url>` blocks: the `/speeches/central-bank` listing page and a media release |
| `detail_20261208.html` | `https://www.bis.org/speeches/20261208-expanding-opportunity-through-islamic-finance` | real `<head>` + the body's PDF anchor only |
| `detail_20260730.html` | `https://www.bis.org/speeches/20260730-additional-monetary-policy-tools-reflections-and-new-framework` | same; a migrated speech (old `/review/r260701f`, re-dated by BIS) |
