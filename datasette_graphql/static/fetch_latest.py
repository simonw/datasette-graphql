"""
Download the bundled GraphiQL and React files into this directory.

GraphiQL 4.1.2 is the last release that uses CodeMirror - GraphiQL 5 moved to
the Monaco editor, which does not support mobile browsers - and the last with
a UMD build. React 18.3.1 is the last React release with UMD builds.

Run from this directory, then delete the files for the previous versions:

    python fetch_latest.py
"""

import urllib.request

FILES = (
    (
        "https://unpkg.com/react@18.3.1/umd/react.production.min.js",
        "react.production.18.3.1.min.js",
    ),
    (
        "https://unpkg.com/react-dom@18.3.1/umd/react-dom.production.min.js",
        "react-dom.production.18.3.1.min.js",
    ),
    (
        "https://unpkg.com/graphiql@4.1.2/dist/index.umd.js",
        "graphiql.4.1.2.min.js",
    ),
    (
        "https://unpkg.com/graphiql@4.1.2/dist/style.css",
        "graphiql.4.1.2.css",
    ),
)


def fetch(url, filename):
    with urllib.request.urlopen(url) as response:
        content = response.read()
    with open(filename, "wb") as fp:
        fp.write(content)
    print(filename, len(content))


if __name__ == "__main__":
    for url, filename in FILES:
        fetch(url, filename)
