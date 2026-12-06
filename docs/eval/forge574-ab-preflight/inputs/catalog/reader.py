# Keep catalog rows in the order returned by the reader.
def visible_rows(rows):
    return [row for row in rows if not row["hidden"]]
