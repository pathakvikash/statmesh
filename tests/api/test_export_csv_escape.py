from statmesh.export import csv_chunks


def test_formula_cells_escaped_numbers_untouched():
    rows = [['=HYPERLINK("http://x","y")', "-cmd", "@a", "+1", "\tx", -3.5, -2]]
    out = b"".join(csv_chunks(["a", "b", "c", "d", "e", "f", "g"], [rows])).decode()
    body = out.split("\r\n")[1]
    assert body == '"\'=HYPERLINK(""http://x"",""y"")",\'-cmd,\'@a,\'+1,\'\tx,-3.5,-2'
