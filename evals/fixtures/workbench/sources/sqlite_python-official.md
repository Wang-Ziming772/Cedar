### sqlite3¶

- Add a command-line interface. (Contributed by Erlend E. Aasland in gh-77617.) 
- Add the - `sqlite3.Connection.autocommit`attribute to- `sqlite3.Connection`and the- *autocommit*parameter to- `sqlite3.connect()`to control- **PEP 249**-compliant transaction handling. (Contributed by Erlend E. Aasland in gh-83638.)
- Add - *entrypoint*keyword-only parameter to- `sqlite3.Connection.load_extension()`, for overriding the SQLite extension entry point. (Contributed by Erlend E. Aasland in gh-103015.)
- Add - `sqlite3.Connection.getconfig()`and- `sqlite3.Connection.setconfig()`to- `sqlite3.Connection`to make configuration changes to a database connection. (Contributed by Erlend E. Aasland in gh-103489.)
