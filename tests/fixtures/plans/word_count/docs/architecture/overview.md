# Architecture

One module, `wordcount/cli.py`: `count_words(text: str) -> int` (pure) and `main(argv) -> int`
(reads the file, prints the count or an error, returns the exit status). Unit tests cover
`count_words`; acceptance tests run the installed `wordcount` command as a subprocess.
