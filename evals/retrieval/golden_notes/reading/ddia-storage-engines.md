# 阅读笔记：《Designing Data-Intensive Applications》第 3 章

最后更新：2026-08-29

## LSM-Tree 与 B-Tree 存储引擎权衡

### B-Tree 的特点

- 以固定大小的页（常见 4KB）为单位就地更新，随机读非常快，因为每个键在索引里只有一个明确位置。
- 写放大相对较高，需要配合 Write-Ahead Log（WAL）保证崩溃恢复原子性。

### LSM-Tree（日志结构合并树）的特点

- 写入先追加进内存有序表（MemTable）并落顺序日志，写吞吐极高，适合写多读少场景（如 RocksDB、Cassandra）。
- 后台持续执行 SSTable 合并压缩（Compaction），读不存在的键时需要靠布隆过滤器（Bloom Filter）跳过无关文件以减少磁盘 IO。

## 个人启发

事件溯源型的追加写入（append-only log）和定时做非破坏式压缩，在思想上与 LSM-Tree 一脉相承。
