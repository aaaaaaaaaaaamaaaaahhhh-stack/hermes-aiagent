# Curated Creator Intelligence

## Topic source

`research/curated_channels.json` is the only source of approved creator channels.
It starts empty. Users add, disable, and remove channels by editing JSON. Runtime
code reads the registry and never adds or approves entries.

`research/creator_intelligence.py` uses yt-dlp from the Hermes agent virtual
environment to inspect approved channels' public Shorts metadata with downloads
disabled. It stores only channel/video IDs and names, URL, title, publication date,
public view count, duration, observation timestamps, and explicit Shorts evidence.
It does not request media, descriptions, captions, subtitles, scripts, or transcripts.

The metadata cache is research state, not learning memory. Topic patterns are
derived from titles, recurrence counts distinct approved channels, and view
velocity is compared within the same creator against comparable videos. Missing
and stale data remains unknown and triggers editorial-only fallback. Performance
is historical public-view evidence, not search volume or predicted future views.

## Selection and production

`topic_selector.select_topic()` preserves the existing editorial rubric and exact
and similarity duplicate penalties. It combines editorial score (70%) with
creator evidence (30%) when fresh evidence is available. It rejects topics outside
the MindDecoded niche and chooses an original angle that is not a close match to
observed creator titles.

The orchestrator refreshes the metadata cache, calls the selector once, and passes
the selected topic plus aggregate title-free evidence to the production model.
The model must keep that exact selected topic in `project.json`; it may write an
original title, hook, and script for it but may not select a competing topic.

## Persistence and migration

Learning summaries and selected topics are merged by `learning/update_learning.py`
without triggering an analytics refresh. The renderer routes topic-history
appends through that mechanism. Existing `learning/topics_used.json`,
`learning/performance_memory.json`, `learning/growth_strategy.json`,
`learning/creator_candidates.json`, and
`learning/creator_script_learning_state.json` are preserved. Broad-search
candidate data is never treated as user approval. The transcript-based creator
learner is not called by this architecture.
