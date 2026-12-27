# Categories

The category collectors (one folder per category, with its seeds, directories and hub lists) and the code they
share. See `engine/ARCHITECTURE.md`. A category owns no database of its own: its rows live in its lake shard
(`lake/shards/<category>.json` in S3), with hidden rows beside it.
