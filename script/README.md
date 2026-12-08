# ZDoom Wiki Extractor

This tool extracts content from a ZDoom Wiki MediaWiki XML dump and converts it to GitHub-flavored Markdown files.

## Requirements

- Python 3.8+
- `pypandoc` (requires Pandoc 2.0+ installed)
- `lxml`
- `rich`

Install dependencies:
```bash
pip install pypandoc lxml rich
```

Ensure Pandoc is installed on your system:
```bash
pandoc --version
```
If not installed, download it from [pandoc.org](https://pandoc.org).

## Usage

### Basic

```bash
python extract_wiki.py
```

This will:
- Read from `backup/zdoom-wiki.xml` (default)
- Output Markdown files to `pages/` (default)
- Use all available CPU cores for parallel conversion
- Include YAML front matter in output files
- Reuse unchanged pages from the extraction cache (see [Incremental extraction](#incremental-extraction))
- Show live conversion progress on stderr (see [Progress](#progress))

### Options

```
--backup PATH   Path to the MediaWiki XML dump (default: backup/zdoom-wiki.xml)
--out PATH      Output directory for Markdown files (default: pages)
--jobs INT      Number of parallel pandoc conversions (default: CPU count)
--no-front-matter  Do not write YAML front matter to output files
--no-cache      Convert every page; neither read nor update the cache manifest
--no-progress   Suppress the progress bar and all progress checkpoints
```

### Example

```bash
python extract_wiki.py --backup /path/to/wiki.xml --out ./output --jobs 4
```

## Output

Each wiki page is converted to a Markdown file with:
- YAML front matter containing metadata (title, ID, categories, etc.)
- The page title as a Markdown heading
- Converted content with:
  - Internal links converted to relative Markdown links
  - Images converted to absolute URLs
   - Templates preserved in original form
   - Code blocks properly formatted

## Progress

While pages are converted, a progress indicator is shown on stderr. Its total is the number of pages in the dump, and every completed page advances it once, including pages reused from the cache (see [Incremental extraction](#incremental-extraction)), so an all-cached run still runs from 0 to the page count.

It shows completed/total pages and percentage, elapsed conversion time, pages per second and ETA, and five counters: `converted` (pages actually converted, i.e. not cache hits, matching `Pages converted:` in the summary), `cache hits`, `written`, `unchanged` (completed pages whose file was not rewritten, including cache hits, matching `unchanged` in the summary) and `failed` (Pandoc failures). Rate and ETA are based on all completed pages, not only Pandoc conversions.

- On an interactive terminal (stderr attached to a terminal): a single auto-refreshing progress bar rendered with Rich whose final state stays visible.
- When stderr is not a terminal (redirected to a file, piped, CI logs): plain text without terminal escape codes: an initial checkpoint, then a checkpoint at most once every 2 seconds, then a final checkpoint.

All progress output goes to stderr, while the final summary still goes to stdout with the same fields and exit statuses as before, so stdout stays machine-readable. `Read N pages from ...` is printed right after the dump has been parsed (before conversion starts) and is not repeated.

Pass `--no-progress` to disable the bar and every checkpoint, including the final one; the normal summary is still printed.

## Incremental extraction

Converting every page with Pandoc is slow, so the extractor caches its results in a manifest file, `<out>/.extract-manifest.json`. On a later run a page is reused from the cache (no Pandoc conversion, no file write) only when its generated Markdown would be byte-for-byte identical to the file that already exists. The XML dump is still parsed on every run.

A cached page is reused only when all of the following hold:

- The page is unchanged: same title, namespace, page ID, redirect target, revision ID, revision timestamp, content model and text.
- The link index is unchanged. Internal links are resolved against the titles of all pages, so adding, removing or renaming any page invalidates every cached page.
- The page would still be written to the same file name.
- The existing `.md` file is present and its SHA-256 matches the hash recorded in the manifest. Missing, manually edited or corrupted files are regenerated.
- The front matter setting, Pandoc version and converter version match the ones recorded in the manifest.

A missing, unreadable or incompatible manifest is treated like a first run: every page is converted and a new manifest is written at the end of the run.

Rules for the output directory:

- The Markdown files are generated output and manual edits to them are not preserved: a file that no longer matches its cached content is overwritten with the regenerated page.
- Files whose content would not change are not rewritten, so their timestamps stay stable.
- Pages that disappear from the dump are not deleted from the output directory.
- When a Pandoc conversion fails, the raw wikitext is written as a fallback code block, the failure is reported and the run exits with status 1. Failed pages are never cached, so they are retried on every following run.

To force a full conversion without reading or updating the manifest, pass `--no-cache`. Byte-identical files are still not rewritten.

If you change the code that produces the Markdown output, bump `CONVERSION_VERSION` in `script/extract_wiki.py` so that cached pages are regenerated.

## Notes

- Page titles are sanitized to avoid filesystem issues (e.g., `CON` becomes `CON_.md`)
- Colliding page titles are disambiguated with numeric suffixes
- SHA-1 mismatches are reported but do not stop processing
- Pandoc conversion errors are caught and reported without stopping the entire process

## Testing

Run the test suite:
```bash
python -m pytest test_extract_wiki.py -v
```

Tests cover:
- SHA-1 hashing
- Revision selection
- Filename sanitization
- Link rewriting
- Template preservation
- Image handling
- Front matter generation
- Case-insensitive link resolution
- Incremental extraction cache
- Conversion progress reporting
