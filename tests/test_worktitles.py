import unittest

from lfmshim.worktitles import Code, key_of, movement, named_form, parse, tidy, under


class KeyTests(unittest.TestCase):
    def test_keys_in_several_languages(self):
        for text, key in (("Nocturne in C‐sharp minor", "C-sharp minor"), ("Étude in E♭ major", "E-flat major"),
                          ("Intermezzo in es-Moll", "E-flat minor"), ("Nr. 1 h-moll: Agitato", "B minor"),
                          ("Sonate en si bémol mineur", "B-flat minor"), ("Concerto in re minore", "D minor"),
                          ("Соната до-диез минор", "C-sharp minor"), ("Walzer As-Dur", "A-flat major"),
                          ("Concerto in Bb major", "B-flat major")):
            with self.subTest(text):
                self.assertEqual(key_of(text), key)

    def test_no_key(self):
        for text in ("One major discovery", "Symphony in C", "Das minderjährige Lied", "Mazurka in A"):
            with self.subTest(text):
                self.assertEqual(key_of(text), "")

    def test_the_first_key_counts(self):
        self.assertEqual(key_of("Modulating Prelude F major to E minor"), "F major")


class TitleTests(unittest.TestCase):
    def check(self, title, **expected):
        found = parse(title)
        for name, value in expected.items():
            with self.subTest(title, field=name):
                self.assertEqual(getattr(found, name), value)

    def test_numbered_piece_in_an_opus(self):
        self.check("Nocturne no. 4 in F major, op. 15 no. 1: Andante cantabile", genre="Nocturne", number=4,
                   key="F major", opus="15", opus_number="1", form="nocturne", rest="Andante cantabile", several=False)

    def test_nickname_and_catalogue(self):
        self.check("Symphony no. 41 in C major, K. 551 \"Jupiter\"", genre="Symphony", number=41, key="C major",
                   codes=(Code("K", "551"),), nickname="Jupiter", opus="")
        self.check("Sonata for Piano no. 8 in C minor, op. 13 “Pathétique”", genre="Piano Sonata", number=8, opus="13",
                   nickname="Pathétique", instruments=("piano",))

    def test_one_genre_for_every_way_to_say_it(self):
        for title in ("Piano Sonata no. 2", "Sonata for Piano no. 2", "Klaviersonate Nr. 2", "Sonate für Klavier Nr. 2",
                      "Sonate pour piano n° 2"):
            self.check(title, genre="Piano Sonata", number=2)
        self.check("Streichquartett Nr. 5", genre="String Quartet", number=5)
        self.check("Симфония №6 си минор, соч. 74", genre="Symphony", number=6, key="B minor", opus="74")

    def test_double_concertos_are_not_counted_with_solo_concertos(self):
        self.check("Concerto for Two Violins in D minor, BWV 1043", genre="Concerto", codes=(Code("BWV", "1043"),))
        self.check("Violin Concerto in E major, BWV 1042", genre="Violin Concerto")

    def test_catalogue_numbers(self):
        for title, written in (("Requiem in D minor, KV 626", "K. 626"), ("Fantasia, K. 385g/397", "K. 385g/397"),
                               ("Goldberg-Variationen, BWV 988: Aria", "BWV 988"), ("Erlkönig, D. 328", "D. 328"),
                               ("Quartet, Hob. III:77", "Hob. III:77"), ("Für Elise, WoO 59", "WoO 59"),
                               ("Concerto in E major, op. 8 no. 1, RV 269 “La primavera”", "RV 269")):
            with self.subTest(title):
                self.assertEqual([str(c) for c in parse(title).codes], [written])

    def test_letters_that_are_no_catalogue(self):
        for title in ("Suite in D", "Vitamin K 2", "Prelude in C, arranged"):
            self.check(title, codes=())

    def test_posthumous_opus(self):
        self.check("Nocturne no. 20 in C-sharp minor, op. posth.", opus="posth.", number=20)

    def test_french_ordinals(self):
        self.check("Première Gymnopédie", number=1, genre="Gymnopédie")
        self.check("Première pensée Rose + Croix", number=0)

    def test_titles_that_announce_several_pieces(self):
        for title in ("Nocturnes, op. 9", "6 Klavierstücke, op. 118", "Trois Gymnopédies", "3 Sonatas", "Hungarian Dances",
                      "24 Préludes, op. 28", "Lieder, op. 3", "Due sonate"):
            self.check(title, several=True)
        for title in ("Nocturne, op. 9 no. 1", "Lieder eines fahrenden Gesellen", "Sonate en la", "Kinderszenen, op. 15",
                      "Goldberg-Variationen", "16 Waltzes, op. 39", "Die Kunst der Fuge"):
            self.check(title, several=False)

    def test_colon_inside_quotes_or_brackets_starts_nothing(self):
        self.check('Aria "Komm: bleib", K. 5', rest="", head='Aria "Komm: bleib", K. 5')

    def test_empty(self):
        self.check("", head="", genre="", number=0, several=False)

    def test_tidy(self):
        self.assertEqual(tidy(" B♭  major ‐ x "), "B-flat major - x")


class MovementTests(unittest.TestCase):
    def test_numerals(self):
        symphony = "Symphony no. 5 in C minor, op. 67"
        self.assertEqual(movement(symphony + ": II. Andante con moto", [symphony]), ("II", 2, "Andante con moto"))
        self.assertEqual(movement(symphony + ": IV. Allegro", [symphony]), ("IV", 4, "Allegro"))
        self.assertEqual(movement("24 Préludes: No. 15 in D-flat major", ["24 Préludes, op. 28"]),
                         ("15", 15, "in D-flat major"))

    def test_words_that_start_like_a_numeral(self):
        self.assertEqual(movement("Requiem: Lacrimosa", ["Requiem"]), ("", 0, "Lacrimosa"))
        self.assertEqual(movement("Requiem: Introitus", ["Requiem"]), ("", 0, "Introitus"))

    def test_divisions(self):
        opera = "Die Zauberflöte, K. 620"
        self.assertEqual(movement(opera + ": Akt II", [opera])[1], 2)
        self.assertEqual(movement(opera + ": Akt II. No. 9 Marsch der Priester", [opera + ": Akt II", opera]),
                         ("9", 9, "Marsch der Priester"))
        self.assertEqual(movement("Goldberg-Variationen, BWV 988: Variatio 24. Canone", ["Goldberg-Variationen, BWV 988"]),
                         ("24", 24, "Canone"))

    def test_title_that_does_not_repeat_the_parent(self):
        self.assertEqual(under("Gute Nacht", ["Winterreise, D. 911"]), "Gute Nacht")
        self.assertEqual(under("Nocturne in B-flat minor: Larghetto", ["Waltzes"]), "Nocturne in B-flat minor: Larghetto")

    def test_form_named_after_the_number(self):
        self.assertEqual(named_form("in D minor. Capriccio. Presto energico"), ("Capriccio", "capriccio"))
        self.assertEqual(named_form("Intermezzo in a-Moll. Allegro"), ("Intermezzo", "intermezzo"))
        self.assertEqual(named_form("in A minor. Moderato"), ("", ""))


if __name__ == "__main__":
    unittest.main()
