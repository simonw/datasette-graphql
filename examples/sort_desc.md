# Table search

```graphql
{
    users(sort_desc: points) {
        nodes {
            name
            points
        }
    }
}
```
[Try this query](https://lite.datasette.io/?install=simonw/datasette-graphql@main&url=https://gist.githubusercontent.com/simonw/77d1a7cdb8df33e32b5f7fcd9c31405d/raw/fixtures.db#/graphql/fixtures?query=%0A%7B%0A%20%20%20%20users%28sort_desc%3A%20points%29%20%7B%0A%20%20%20%20%20%20%20%20nodes%20%7B%0A%20%20%20%20%20%20%20%20%20%20%20%20name%0A%20%20%20%20%20%20%20%20%20%20%20%20points%0A%20%20%20%20%20%20%20%20%7D%0A%20%20%20%20%7D%0A%7D%0A)

Expected output:

```json
{
    "users": {
        "nodes": [
            {
                "name": "cleopaws",
                "points": 5
            },
            {
                "name": "simonw",
                "points": 3
            }
        ]
    }
}
```
