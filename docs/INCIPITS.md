# Opening bars

`work.getIncipits` and `composer.getIncipits` read the opening bars of works from `incipits.db` in the data
directory. No service has them by MusicBrainz ID, so `tools/incipits` collects them, run by hand on a
computer, not on the server. The server only gets the finished file, of some megabytes.

The notation from other collections is not in this repository and must not be added to it: some of it is not for
commercial use, and all but CC0 asks for its source to be named. The file says where each opening comes from.
Only what was transcribed for the shim is here, in `tools/incipits/hand`.

## Sources

| Source | License | What for |
| --- | --- | --- |
| [RISM](https://rism.info), the catalogue of musical sources | CC BY 3.0 | One voice, found by catalogue number. Nearly everything by Bach, Mozart, Vivaldi, much by Haydn, Schubert and others until about 1850. |
| [OpenScore](https://openscore.cc) Lieder and String Quartets | CC0 1.0 | Whole scores |
| [Hauptstimme](https://github.com/MarkGotham/Hauptstimme) (OpenScore Orchestra) | CC0 1.0, the choice of the melody CC BY-SA | The melody of orchestral works, put together from the instruments that have it |
| [DCML](https://github.com/DCMLab) corpora | CC BY-NC-SA 4.0 | Whole scores, mostly for piano |
| [ASAP](https://github.com/fosfrancesco/asap-dataset) | CC BY-NC-SA 4.0 | Whole scores for piano |
| [PDMX](https://zenodo.org/records/15571083), only `subset:no_license_conflict` | CC0 or public domain | Scores from musescore.com |
| [Mutopia](https://www.mutopiaproject.org) | in each file | LilyPond files |
| Wikipedia, `<score>` in a fixed version of an article | CC BY-SA 4.0 | Themes that the article says are the opening |
| `tools/incipits/hand`, transcribed from printed scores in the [Internet Archive](https://archive.org) | CC0 1.0 | Openings that none of the others has. Each file names its score, and has just the bars that are shown. |

`tools/incipits/scores.tsv` lists which file has which work, and from which bar. Lines were checked by hand for
catalogue number, title, key and instruments, or found by rules that are as strict: scores from PDMX that have
the work's catalogue number, and for the keyboard also its key signature, or for voices a word of its title.
Where such a work had an opening from another source, 255 of 266 began alike. The others were mostly another
edition, or began with another voice. A line there counts more than RISM, because it has both hands or
all voices. Works by composers who died less than 70 years ago are left out.

RISM's openings are matched by a program: same composer, same catalogue number, same key and a key signature
that goes with it. For movements the title must fit too, for arias and recitatives the first words. Each opening
of a source goes to one movement, and to none if several fit equally well. Arrangements are left out, and so are
instruments that begin with rests of several bars, and the fast part of a movement with a slow introduction. If sources
disagree, the opening that most of them have is used. If equally many have each, one of them is used only if the
difference is a few notes or the voice (the singer in one, the piano in the other), otherwise none. Where the
program is wrong, `scores.tsv` has a line with `rism`, the number of the source and the movement in it, or with
`none`. An arrangement or second entry of a work on MusicBrainz gets the opening of the original, and says so
(`of`), unless it has a line with `none`.

## Making the file

It needs Python 3.11, [Node.js](https://nodejs.org) with the package `verovio`, MuseScore 4, LilyPond 2.24 and
a running shim with the composers' catalogues.

```sh
mkdir work && cp tools/incipits/verovio.mjs work/ && (cd work && npm install verovio)
# RISM's export, about 560 MB: https://rism.digital/exports/source-latest.xml.gz
# PDMX: only the .mxl files named in scores.tsv, all in one folder
python tools/incipits/collect.py --shim http://127.0.0.1:9549 --rism source-latest.xml.gz --pdmx pdmx \
  --musescore mscore --lilypond lilypond --verovio work --cache cache --out incipits.db --verbose \
  $(grep -v '^#' tools/incipits/composers.tsv | cut -f1)
```

The arguments at the end are the composers' MusicBrainz IDs. `composers.tsv` has the best known ones whose music is
in the public domain, so that new music in a library usually finds its openings there. Add a line for another
composer. Name all of them each time: the file is made anew, from what is in `cache` where possible. A new export
from RISM is noticed. The first run takes some hours for all of them, most of it for their catalogues from
MusicBrainz, later ones about ten minutes. Lines with `!!` are files that did not work. Delete `cache/works` to get
new catalogues. `--verbose` prints what to check by hand, above all where a score and RISM begin differently.

LilyPond files can contain programs. The tool refuses those that use commands for files or other programs,
but read a new one from Mutopia or Wikipedia anyway before adding it to `scores.tsv`.

Then copy it next to `lfmshim.sqlite3` on the server, in one step, so that no request sees half a file:

```sh
scp incipits.db server:~/.local/share/lfmshim/incipits.new
ssh server mv ~/.local/share/lfmshim/incipits.new ~/.local/share/lfmshim/incipits.db
```

No restart is needed.
