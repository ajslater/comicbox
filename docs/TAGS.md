# 🏷️ Tag Translations

This is a rough table of how Comicbox handles tag translations between popular
comic book metadata formats.

| Comicbox                 | ComicInfo                                                                                | MetronInfo                 | ComicBookInfo                                                             | CoMet             |
| ------------------------ | ---------------------------------------------------------------------------------------- | -------------------------- | ------------------------------------------------------------------------- | ----------------- |
| age_rating               | AgeRating                                                                                | AgeRating                  |                                                                           |
| alternative_issue        |                                                                                          | AlternativeNumber          |                                                                           |
| arcs                     | StoryArc, StoryArcNumber, AlternateSeries and AlternateNumber (read)                     | Arcs                       |
| bookmark                 |                                                                                          |                            |                                                                           | lastMark          |
| characacters             | Characters                                                                               |                            |                                                                           | character         |
| country                  |                                                                                          |                            | country                                                                   |
| credits                  | Writer, Penciller, Inker, Colorist, Letterer, CoverArtist, Editor, Translator, Publisher | Credits                    | colorist, coverDesigner, creator, editor, inker, letter, penciller writer |
| collection_title         |                                                                                          | CollectionTitle            |
| community_rating         | CommunityRating                                                                          | CommunityRating            | rating                                                                    |
| cover_image              |                                                                                          |                            |                                                                           | coverImage        |
| date                     | Year, Month, Day                                                                         | CoverDate, StoreDate       | publicationDay, publicationMonth, publicationYear                         | date              |
| ext                      |
| original_format          |
| genres                   | Genre                                                                                    | Genres                     | genre                                                                     | genre             |
| primary_id_source        |                                                                                          | IDS@primary, URLs@primary  |
| identifiers              | GTIN                                                                                     | IDS, GTIN                  |                                                                           | identifier        |
| urls                     | Web                                                                                      | URLs                       |
| imprint                  | Imprint                                                                                  |                            | Publisher.Imprint                                                         |
| issue                    | Number                                                                                   | Number                     | issue                                                                     | issue             |
| language                 | LanguageISO                                                                              | Series@lang                |                                                                           | language          |
| locations                | Locations                                                                                | Locations                  |
| manga                    | Manga                                                                                    |
| manga_volume             |                                                                                          | MangaVolume                |
| monochrome               | BlackAndWhite                                                                            |
| notes                    | Notes                                                                                    | Notes                      |
| original_format          | Format                                                                                   | Series.Format              |
| page_count               | PageCount                                                                                | PageCount                  |
| pages                    | Pages                                                                                    |                            | pages                                                                     | pages, coverImage |
| publisher                | Publisher                                                                                | Publisher                  | publisher                                                                 | publisher         |
| prices                   |                                                                                          | Prices                     |                                                                           | price             |
| protagonist              | MainCharacterOrTeam                                                                      |
| reading_direction        |                                                                                          |                            |                                                                           | readingDirection  |
| remainders               |
| reprints                 |                                                                                          | Reprints                   | isVersionOf                                                               |
| review                   | Review                                                                                   |
| rights                   |                                                                                          |                            |                                                                           | rights            |
| scan_info                | ScanInformation                                                                          |
| series                   | Series                                                                                   | Series                     | series, numberOfVolumes                                                   | series            |
| series.alternative_names |                                                                                          | Series.AlternativeNames    |
| series.start_year        |                                                                                          | Series.StartYear           |
| series.end_year          |                                                                                          | Series.EndYear             |
| series.status            |                                                                                          | Series.Status              |
| series.summary           |                                                                                          | Series.Summary             |
| title                    | Title                                                                                    | Stories                    | title                                                                     | title             |
| series_groups            |
| stories                  | Title                                                                                    | Stories                    | title                                                                     | title             |
| summary                  | Summary                                                                                  | Summary                    | comments                                                                  |
| tagger                   |                                                                                          |                            |                                                                           |
| tags                     | Tags                                                                                     | Tags                       | tags                                                                      |
| teams                    | Teams                                                                                    |
| universes                |                                                                                          | Universes                  |
| updated_at               |                                                                                          | LastModified               | lastModified                                                              |
| volume                   | Volume, Count                                                                            | MangaVolume, Series.Volume | volume, numberOfIssues                                                    | volume            |

## Title and Stories

`title` and `stories` say one thing twice. A title is its stories joined by a
semicolon and a space, and a title with a semicolon in it reads as several
stories: `Batman; or, The Bat` is two.

The highest-ranked source that gives either one decides both. Patches (`-m`,
`--import` and the write API) rank above online answers, which rank above the
comic's own tags, which rank above its filename.

- A source that gives only stories rebuilds the title from them.
- A source that gives only a title rebuilds the stories from it. A story it
  still names keeps its identifiers.
- A source that gives both keeps both, even when they differ.

A patch that gives only stories, merged with `--merge-mode additive` (the
default) or `replace`, adds them to the comic's stories. If the comic holds its
stories only as a title, as a ComicInfo-only comic does, it adds them to the
title. With `update`, the patch's stories replace the comic's, and the title
follows.

Deleting `title` or `stories` with `-D` deletes both, since each would rebuild
the other. Deleting one story by its path, such as `-D "stories.Some Story"`,
rebuilds a title that was made of the stories from the ones left.

`-P c` prints the computed metadata, where a "from stories" or "from title"
entry shows that one was built from the other.
