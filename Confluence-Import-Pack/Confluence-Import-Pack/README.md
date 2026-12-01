# Confluence: export and import

Every document in this repository is published to Confluence as a page tree:

```
AI Voice Platform on Azure
├── PoC – Overview
├── PoC – High-Level Design
├── Solution Design (target state)
├── Architecture diagrams
├── Deployment guide (Terraform)
└── Changelog
```

The tree, titles, sources and attachments are defined in [`pages.json`](pages.json).
Ready-to-use outputs for every page are in [`build/<page>/`](build/):

| File | Use it for |
| --- | --- |
| `page.storage.xhtml` | Confluence storage format – what the sync tool and the REST API publish |
| `page.wiki.txt` | Manual paste: editor **+ → Markup → Confluence wiki** |
| `page.docx` | Confluence built-in import: **+ Create → Import → Word** (or page **⋯ → Import Word**) |
| `attachments/` | Images and files the page shows or links to (upload these for manual methods) |

## Option 1 – Automated sync (recommended)

Requires Python 3.9+ and [pandoc](https://pandoc.org/installing.html). Confluence Cloud only.

```bash
export CONFLUENCE_URL=https://<your-site>.atlassian.net
export CONFLUENCE_EMAIL=<you@company.com>
export CONFLUENCE_API_TOKEN=<token from id.atlassian.com/manage-profile/security/api-tokens>
export CONFLUENCE_SPACE_KEY=<SPACEKEY>
export CONFLUENCE_PARENT_ID=<optional parent page id>

make confluence-build        # regenerate build/ from the Markdown sources
make confluence-push-dry     # show what would be created/updated
make confluence-push         # create or update all pages + upload attachments
make confluence-pull         # download pages back to docs/confluence/pulled/ as Markdown
```

- **Export (repo → Confluence):** `push` finds each page by title in the space, creates it under its parent
  or updates it as a new version, and uploads/updates attachments (images, PDFs, Word, draw.io).
- **Import (Confluence → repo):** `pull` writes `page.md`, `page.storage.xhtml` and `attachments/` per page to
  `docs/confluence/pulled/`. Review with `diff`, copy accepted edits into the source Markdown, commit,
  then `push` again. Pulled files are git-ignored so nothing changes in the repo until you decide.
- The GitHub Action `.github/workflows/confluence.yml` runs `push` on demand or when docs change on `main`
  (set the secrets listed in that file).

## Option 2 – Paste wiki markup (no tools)

1. Create the page with the title from `pages.json`; upload the files in `build/<page>/attachments/`.
2. In the editor: **+ → Markup** (or type `/markup`) → **Confluence wiki** → paste `build/<page>/page.wiki.txt`.
3. Images render from the uploaded attachments.

## Option 3 – Import Word (no tools)

In Confluence: **+ Create → Import → Word document** and choose `build/<page>/page.docx`
(images are embedded). Use this when the page should be edited only in Confluence afterwards.

## Notes

- Page titles must be unique in the space; the sync tool matches pages by title.
- Diagrams: the `.drawio` file is attached to the diagrams and overview pages. With the
  *draw.io for Confluence* app you can insert it as an editable diagram.
- Every generated page ends with a note pointing to its source file in this repository.
- Confluence Data Center/Server: use Option 2 or 3 (the sync tool targets the Confluence Cloud REST API v2).
