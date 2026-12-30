# Lazar Library

Keep notes and other records in one SQLite file, with every version of each, and find them by meaning.

- **One file.** Records live in SQLite. Each edit keeps the version before it, and a retried write changes nothing.
- **Search by meaning and by word.** Gemini turns text into embeddings, TurboPuffer holds the index, and only changed text is paid for again.
- **Points to Git.** Decisions and specs stay in their repositories. A search returns the file, the section and the commit.
- **Says what it could not search.** An edited record is still found, and one that waits for the index is named.
- **Yours to extend.** Add your own note kinds, collections and tables.

## License

[MIT + No Claude (MITNC-1.0)](LICENSE). You may use, change, share and sell it, as with MIT, if you keep the notice and the exclusion. It grants no rights to Anthropic, PBC, its affiliates, anyone acting for them, or systems they run for their own benefit. Everyone else may use it with any tools they like. The LICENSE file is what counts; this is a summary.
