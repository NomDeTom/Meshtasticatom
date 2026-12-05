# 713_westcoast

Anonymised observed world, US MediumFast mesh, keyed rigid transform. The `364_westcoast` component plus 349 missing nodes attached by the 1,055 surviving one-way links under the 4 dB reverse assumption.

- Links: 721 base pairs + 1,055 survivor pairs (1,776 pairs, 3,552 directed). The observed direction keeps its measured median SNR; the reverse is synthesised at observed − 4 dB. Each link carries `provenance` (`base`, `observed`, `synthesised`) and `synthesised`; the added pairs use `kind=one_way_survivor`.
- Positions: the 364 subset matches `364_westcoast`; 193 of the 349 survivors have no capture position and are placed deterministically 5–25 m from the nearest positioned survivor (`position_source=imputed_neighbour`, `position_source_index`); the rest use the capture position with the same projection/transform (`position_source=capture`).
- Source: read-only `/home/user/mesh-corpus/baymesh/raw`; exact node list `/home/user/irate-box-wt/scratch/oneway-links/nodes_713.txt`; generator `/home/user/irate-box-wt/scratch/oneway-links/build_713_world.py`.
