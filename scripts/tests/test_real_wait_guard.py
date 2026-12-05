"""Refuse unreviewed real waits and stale exceptions in all four CI test suites."""
from __future__ import annotations

import ast
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import shlex
import unittest
import warnings
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = Path(__file__).with_name('real_wait_allowlist.json')
TEST_ROOTS = ('.agentic/tests', 'scripts/tests', 'global/awf/tests',
              'global/awf-portable/tests')
BASE = '819990fea643100543433f48bd1323a137196ddf'
CLOCKS = frozenset('time.' + name for name in
                   ('time', 'monotonic', 'perf_counter', 'time_ns', 'monotonic_ns', 'perf_counter_ns'))
# Reviewed slice 4 identities retain real waits; inert fixture identities shrink.
# BASELINE removal must remove its seal digest in the same reviewed change.
# Restoring only the JSON entry then fails; changing this guard needs review.
REVIEWED_IDENTITIES = Counter('''
0221b3c3b978ec420079eff536eefc79da3b282d7d66848e81f1cb5310efcde3
05c04ffab5a9df5fdd9ea8c0ed3e2c708aff267a0e5366b5b92dcbaad99cfd0a
060f5d5515b3516b97c4e19065b0779dc5e7a153992f03e6bda70a1385e652d9
0879a92c565c9fa456b46d1dd171f03f8a0efefa09676fbe1aa2283dee9e1fd4
09c1a4f9e9868e71812f3b1b3eff5d0f007dfcd7088982def80fd16ba1c3d604
0bf9ee1c785fa48318a25b3b3acb595403ffbc21fac27cc4bcfe09ebfa47d8e4
0c00d1afa99961d76f4d815540049556d712700c63fd92253c63b8cafd493c99
0c30dac20ec36f40dfeac951989686c9e8a8a79539b8e625dcec12ae69ea8777
10eac9627949e4c76a8d171f5ab1b39336401ef26b8d2b05e46a76fdfae904f6
13a73ef7140c58402ee23b34663f40ed17553095608762ef8caf4d19e1faaf43
14d50e6641f5d4212526326ef8d43cb76a2f5cde096e462d0c0061fdc54787b5
18638a392122a0e9f376c0d1693d97887d637ffa3e151261a4c83540f3ffc1b2
1aee357c13e37bf2d8d6cfc53a2370373cf2ae2fc8547814f4e063b71833a864
1fd8e77c3030978f679ee09410e6720d39ec0da9c2793946634044576d451c13
24f0ad089a58190237345be0eb1051aadbed6a445a37c830aa82edae36bb2c11
272e517922d719ed3554cfa6fd6cf31155791d46610b0b7f9a53ab2d10d9b921
2a10a525eb808234fbda368b1c0ee2e733bf5eea1ec1c87ed30c59c8aa7d33b6
2b4623b98e2b6f368f1e8bc06fd2b0a0a773b03da5f056ed8af6680d2e16d177
2e1e7d77a56a6741478bdc89293d2ad4630479981b748552e59dcd55fadb6ecc
2f19e1e26464a6d16d887161f65038457ec8b85d7678c7f928035b36a9160c82
31d4bcbf90013530e6c068e86d3d089c8170ae94b15bd0f18e3803e829cd65f7
32a18fda599b2296e0ad196d18872c1662bfeb60d64cca1d79261f77b0b9eb30
32e982ec5b21e6bf2007b2ef5728a9943c9f71915f817b4b3092fcbf64e67377
35b8e9da799af499ea22488807141eb319ca947f9f70e4cf9627d5e629555295
3b0fbe32fe029e3f872197b1ef09994e3786843c1af3380b137533cca91e036b
3f836f3d3038f619e4fa9f39ea5e7d0fe4f30e0c37e7a5b4ffc6502d10b4d2cb
41cfcd290e6ae5b3b0d90d73e0e0f7db5fb007ec22134d7d57d6515e5ad26266
437675df1737697a3488d12592d8c3a8d6f0bc75cfa60c9555fc8d7be451465d
446083b503b448b6c2a70bfc4592cec84df4c39a2d6e55beacac50db7a7ccd33
44da305e722ff3057474bb058b66cf869e81689652a95d28e75aec3ef0f22c37
4716abd8d9f31293376b60da8118c0d008cbbbb2170cad8495c4ecec42c3e5bf
47565fd1e6bdc90bb898f6e75f09df5e0ab1753002a12c882b78edc862fb1c7c
4c3a933c0e3f145e365ccab0e5d760e9172186923bab93c2740e94e96d4b396e
4cc8067c40fc32aaec823147ed1d088bb81a62c052ff582ad2a8ff42dc60ad5f
4dc870b14aa2837ca4e51c2e52792ef10734d51a1a13117cbc8a85d9df1c91d5
5448aef8f36e54cbe43f820e8c06bc7d1459143a189f73fb231bb5f100c70349
57f35f186e9b87024638e721ea8fe60917ba440b8e8261e718352084f3c1d7f0
588e0c181f0fc77bb2072eff4ca4fbe0fb1bb73552702e82185e705087b73a02
59d0014127cbaa26fb5b4cd643da280b9db0810e4469b53ba89fd9a145913611
66ce7baee94a038b987aaf1d0d7d2b3ade26d991f52c2a285127ae8d1107b848
68a827651b21a907237b0ce2f50a252df500ef9847b791948e030c3730db7cf7
69f0d4c82c233ec95f8b348bfc094df13929edbd342181fa5ebffe26be42db5c
6a0bf7693c7f82bd6f6055ce3a4d963e9c6f0b79e7a260c08f20d6edb1c4debf
6a675c19dffb7a953244fdf1287e94438c9995533defde5c5665dcdb4881d0b8
6f2bbb66212885cea8f2a3ab1d1b00b9381e23fbd9993366af393e7aeaee5743
733ed26dbd6a4a2763f105a90828406cb04c01c0c3e4ce8d29a3a26cf44f84ce
736e609ffea4da3029885bf4570b697565bec5ce29136e65f8e8aa3d700febd4
73e2feebf2867c014b5e45a45a919be231e99ac8243d6beecd1634fa87551d1d
759a094d5837a91d3208fbb189177da9b055689b794d32f773abb68f3960b096
7725a2b8c66295673a5ba48ccdda6067590580b37177f7a43f79062903378cd4
7b47476d700b96257edef68f471a3c0b562b7da3ce3f53d19b5ac7d6c23e85df
7e99d62286adb283b97cafbe753bbdfa3f02803d11c43748da30a80e7792ac6a
7eb4d31878078b20f7dd207361e3f32d42c6a110346761b0732a335dc9c0b80e
80d8133a719f23cc0ec2c5759ec89202375e999e0d912bb757f3bf45dad1d662
8197c5f8c685833b49080d5bd8fb721d00ad67460dc0dfcadfbcf307751599fa
81e173c942a531131ffc59cb2e662dc0861e36b875cc8d4f61a6119758803dc4
81f417bb08d531bb3876a0faec9e9a0224510bda845ad8c26720e9e4c77e360e
828419bc845d08eae4a92ab1122aa10b3d04ce178b674b67049e67fa5aab8a81
84cd28580d4cc337b06e1dcc30383b2cb0243b2e99f66845efa21d817659fe80
8927504766ac8f6e9699eb202153b1376e749875d37cd6b99053c27acf4e5135
894b7d6db2460b25a9d162a51ac7c27d7173fceb0a552d5f8f498f0cc4fba54b
898cadbdc4ad21375c2a29e3f38a41a6b2c8ac5b1e7d4023c28d20e079bc08e0
8ab680024d916bc686d5e153fa846344c836fc75ab8c7e4bd2edb04c07463c48
8b1e6084068047826aba66109f52f7b0b0fa8f35bbd555141a06095988e97709
8bf1ea7a101f303f669106f5eaaba0d0760da7c34547233a788af67abaff7291
8f832cfb2ba402a9a25063542ce115e74790d9dfc2b8209a441b9bf039a8321f
91114cdfae16d00fcd060907d83940c1a9ff5f4acfe24ac5f07913410611f284
916c6f36d71ec1b430a2d030155f2571eec6d8f319bfd30c21b1f8a15a2ac46a
91d73b47daf795376a6a576da1394022ac63effd149ed2bdc9e7a4bbaa5b7546
92db1a0eece5fa61c87b39738822bba366f5095cb3bb12255f9f40327669c176
948cd843a53d9b017c761fa7c6a0c8219e2caaaf53019e07aa0e3f2675d50ac5
94a3ac5fedc07f904e0f0e1bf8950b3235585a7a073bb2cb9e47c2424cef9aa0
97ae4ba801bce311ca9946441b48dd185ff11c10a24751195d6bb10621bb3613
9c1fb97a712cdb000e3340be8d1a53659772c5fbde6a844d06ec235c46601559
9f28ebdc258e24c05cec57e51474459b8aa1d0cf74b45b051be1c316e369f25c
a13bf848f54ef078cd1f49d1b9b8b2c8f7b18f025189981c505d810c5377417b
a452007f0907aa5cee0b6973f8d8f5d8f2091dbdc580366084264d7c2da1f033
a59ae2cd49e9af8820027598d0b55603ff24a86048e0bc8a134021aec319052f
a6b64442939eaad215140b0a168bc09de27fdbfbf6bb371056edcc0c3b91a91d
a7ff9083ee98bbd50b93922966cbe03f1f1c4501a3687f4530a26f0a741af44c
a80b9b12a23449ca6e6ed25ae43ab7319b85eced109ffb319fc02cda934be79c
aba9634a99212cccfd8dfc724aa43e8210345d247e32166db34f239e3620d8ce
ac4da1599812279214e3f6d63be617149a20207da4dfe75631ccbad6fdb4b1ab
b0a21be5f72386119c0596c0dc0aa287d85bc463bb6f16187baf1d5ae9ae9aab
b57ac24dc489e894f41c72f612c7ce0d57bf41a809ee172cbce9538fadb1aa79
b63c856b7af82d70a7812379eb4940af61aec258cfd08e241e4878133fc831cd
bbfb6feb8779d3776fd2295c27f2973b4d48722049d5653e2ac555918a7172f1
bc9f002c66ce053ffc848b9b884b26564faffa026f4ef9ccfb615b9b01b24056
c0478def1ab61c18dd0e2918b245bd65e33fe187a008cfcf04ce3a48e0c8f45f
c2520f1c27ef043814bf859e8bae578eb293bd703472fe420335601622b2ee71
c30eeda81e2e7165571e209667ff3370030e33e21edc138f675cf611a2805b81
c328f9c2a2ef34d8e168e585f8820cf6d26c3e33129e0267a7df62d5d12ea8fd
c669c9bb1d9f0064368d444184191e00b9c83f579a6ab478a80ad3152e54101e
c6f0adb1923e067bad7b2f73f7ee1bd0a518f810fd2b74309ed195a5bc5cb29e
c736f3e10bc939a6e5cd2a86c54823f0afc620e087f9ea8c8409d3bb89a2ba02
c7ae963bcdf1c3452954b0dba2465f5fab8b8c3eca0e558cde33054c8c153a4d
c9782f4b3bb42be8ce25d1b7c2d0fab37d0e35c660fe4b8739615d94867b48ce
ccf470d51082f98cac36cfb87a0f2fcae6435f6a701403d0c68b0a883e709a3e
d1ecf0d0fa0253ea9fb3bde3bb1ae303666480d6312e272e8eb4c6c70c487157
d2784c9655f4cffb997de47482fc99ad487cd8c583880899655f88bb67c734ec
d2bee030b3e94ab2629f17a80664907049025214a1503884341c71282b266a46
d7afb717fc24e2ca870d6a0cad99ca82786ec7b0aeca59b434500ea8cc2077fb
d9acdf0ca674eb17852a1cc69acb812cf1b95fbe5f8184d899b23419c293d92a
d9fc0d6580688d5802ce809f753e5f21293fa8a1afd3aa22220a651863acef3e
db25db3a719ccdf2470141f289fba5fb05302af5dcca71b8194fc024bdf3c1d6
dc41aa8d3715ecb41c05945d5ba8ab210b43620daefc23b87f1bdad34860f23c
dfe0472afdaadd8cc4ee656914fa3e0dbea76edf48d720c966278c1cfccc6202
e0270a4b5aff48d90dee048bb58aa0521626d99d744a8603b4af927ddf2a1dd2
e07f3203d3cdffdde63bb513c5303ac79de946fd7220e47f821214846d5b0e91
e0d6490008137fb493a5b0444e2a6d879fe301da057091b0aa640b2c000979d4
e1d510f01bea228c248277f361055781ada7501c901b040df323bf3d35c15a83
e218414d0602fd25d119ddd4b4fdcaec821387b5d69e8130ddbf4c45460509fe
e3a3eee3674c7cc9cea7419a7f7fba51958087e7d5e39dd203b0ceff6b009535
e4785766d06ced8e5682928d5f17c5ce8cf13f7e792b35780c794ee06c6bb6bb
e896720003edc0c847d068d5109f8f412777061be3fa3b75ee74b88aad67c0dd
e8bb1dc6c2d8604a39bdb4f8e79b6a2605ba9ade3d1c96bbd0c6709aa6eaa860
eba57ceb4503bc3e3ab32b0e90f4498cac54060f0a014bd687d3764d97cc65ba
ee61024ec21c46aa5784a937e24b79e6642f9746a40e8291c14cb887531ca761
ef62f5b2167e10ef88528018e7614b146f8c99ecd48fa1e3fed09b916091db78
f02312f7494c624ba90c5f3cb717da52198fa8d6ae2ac2df11945e86ceb96d04
f535fc4419cda83be6e8d9018f7e187c0ad03a42c85c912850d6bbeb54ade7e4
f888aea450b0cc7569890da1477efd2e587eddd53794148f12125fea3101dccd
f88b5c9569945621a6fcda004d252971f329b7aed2a88bba936a119f33fdd433
fa194e779270157d9581dd67ba78032369b44bf22dac3a9b0c3c8d606a92bc8b
fb90d4c07201ebe2e72f2f51054963c08dce01652802b8a524608b0af7d70333
fcac599bb00ac89d664c6c7faa730c222911ccd999d6d601b810ed4434f90faa
'''.split())

BASELINE_SEAL = frozenset('''
05c04ffab5a9df5fdd9ea8c0ed3e2c708aff267a0e5366b5b92dcbaad99cfd0a
060f5d5515b3516b97c4e19065b0779dc5e7a153992f03e6bda70a1385e652d9
0879a92c565c9fa456b46d1dd171f03f8a0efefa09676fbe1aa2283dee9e1fd4
0bf9ee1c785fa48318a25b3b3acb595403ffbc21fac27cc4bcfe09ebfa47d8e4
0c00d1afa99961d76f4d815540049556d712700c63fd92253c63b8cafd493c99
0c30dac20ec36f40dfeac951989686c9e8a8a79539b8e625dcec12ae69ea8777
10eac9627949e4c76a8d171f5ab1b39336401ef26b8d2b05e46a76fdfae904f6
13a73ef7140c58402ee23b34663f40ed17553095608762ef8caf4d19e1faaf43
14d50e6641f5d4212526326ef8d43cb76a2f5cde096e462d0c0061fdc54787b5
18638a392122a0e9f376c0d1693d97887d637ffa3e151261a4c83540f3ffc1b2
1aee357c13e37bf2d8d6cfc53a2370373cf2ae2fc8547814f4e063b71833a864
1fd8e77c3030978f679ee09410e6720d39ec0da9c2793946634044576d451c13
24f0ad089a58190237345be0eb1051aadbed6a445a37c830aa82edae36bb2c11
2a10a525eb808234fbda368b1c0ee2e733bf5eea1ec1c87ed30c59c8aa7d33b6
2b4623b98e2b6f368f1e8bc06fd2b0a0a773b03da5f056ed8af6680d2e16d177
2f19e1e26464a6d16d887161f65038457ec8b85d7678c7f928035b36a9160c82
31d4bcbf90013530e6c068e86d3d089c8170ae94b15bd0f18e3803e829cd65f7
32e982ec5b21e6bf2007b2ef5728a9943c9f71915f817b4b3092fcbf64e67377
35b8e9da799af499ea22488807141eb319ca947f9f70e4cf9627d5e629555295
3b0fbe32fe029e3f872197b1ef09994e3786843c1af3380b137533cca91e036b
3f836f3d3038f619e4fa9f39ea5e7d0fe4f30e0c37e7a5b4ffc6502d10b4d2cb
437675df1737697a3488d12592d8c3a8d6f0bc75cfa60c9555fc8d7be451465d
446083b503b448b6c2a70bfc4592cec84df4c39a2d6e55beacac50db7a7ccd33
44da305e722ff3057474bb058b66cf869e81689652a95d28e75aec3ef0f22c37
4716abd8d9f31293376b60da8118c0d008cbbbb2170cad8495c4ecec42c3e5bf
47565fd1e6bdc90bb898f6e75f09df5e0ab1753002a12c882b78edc862fb1c7c
4c3a933c0e3f145e365ccab0e5d760e9172186923bab93c2740e94e96d4b396e
4cc8067c40fc32aaec823147ed1d088bb81a62c052ff582ad2a8ff42dc60ad5f
4dc870b14aa2837ca4e51c2e52792ef10734d51a1a13117cbc8a85d9df1c91d5
5448aef8f36e54cbe43f820e8c06bc7d1459143a189f73fb231bb5f100c70349
57f35f186e9b87024638e721ea8fe60917ba440b8e8261e718352084f3c1d7f0
588e0c181f0fc77bb2072eff4ca4fbe0fb1bb73552702e82185e705087b73a02
59d0014127cbaa26fb5b4cd643da280b9db0810e4469b53ba89fd9a145913611
66ce7baee94a038b987aaf1d0d7d2b3ade26d991f52c2a285127ae8d1107b848
68a827651b21a907237b0ce2f50a252df500ef9847b791948e030c3730db7cf7
69f0d4c82c233ec95f8b348bfc094df13929edbd342181fa5ebffe26be42db5c
6a0bf7693c7f82bd6f6055ce3a4d963e9c6f0b79e7a260c08f20d6edb1c4debf
6f2bbb66212885cea8f2a3ab1d1b00b9381e23fbd9993366af393e7aeaee5743
733ed26dbd6a4a2763f105a90828406cb04c01c0c3e4ce8d29a3a26cf44f84ce
736e609ffea4da3029885bf4570b697565bec5ce29136e65f8e8aa3d700febd4
73e2feebf2867c014b5e45a45a919be231e99ac8243d6beecd1634fa87551d1d
759a094d5837a91d3208fbb189177da9b055689b794d32f773abb68f3960b096
7b47476d700b96257edef68f471a3c0b562b7da3ce3f53d19b5ac7d6c23e85df
7e99d62286adb283b97cafbe753bbdfa3f02803d11c43748da30a80e7792ac6a
7eb4d31878078b20f7dd207361e3f32d42c6a110346761b0732a335dc9c0b80e
80d8133a719f23cc0ec2c5759ec89202375e999e0d912bb757f3bf45dad1d662
8197c5f8c685833b49080d5bd8fb721d00ad67460dc0dfcadfbcf307751599fa
81e173c942a531131ffc59cb2e662dc0861e36b875cc8d4f61a6119758803dc4
81f417bb08d531bb3876a0faec9e9a0224510bda845ad8c26720e9e4c77e360e
828419bc845d08eae4a92ab1122aa10b3d04ce178b674b67049e67fa5aab8a81
8927504766ac8f6e9699eb202153b1376e749875d37cd6b99053c27acf4e5135
898cadbdc4ad21375c2a29e3f38a41a6b2c8ac5b1e7d4023c28d20e079bc08e0
8ab680024d916bc686d5e153fa846344c836fc75ab8c7e4bd2edb04c07463c48
8b1e6084068047826aba66109f52f7b0b0fa8f35bbd555141a06095988e97709
8bf1ea7a101f303f669106f5eaaba0d0760da7c34547233a788af67abaff7291
91114cdfae16d00fcd060907d83940c1a9ff5f4acfe24ac5f07913410611f284
91d73b47daf795376a6a576da1394022ac63effd149ed2bdc9e7a4bbaa5b7546
92db1a0eece5fa61c87b39738822bba366f5095cb3bb12255f9f40327669c176
948cd843a53d9b017c761fa7c6a0c8219e2caaaf53019e07aa0e3f2675d50ac5
94a3ac5fedc07f904e0f0e1bf8950b3235585a7a073bb2cb9e47c2424cef9aa0
97ae4ba801bce311ca9946441b48dd185ff11c10a24751195d6bb10621bb3613
9f28ebdc258e24c05cec57e51474459b8aa1d0cf74b45b051be1c316e369f25c
a452007f0907aa5cee0b6973f8d8f5d8f2091dbdc580366084264d7c2da1f033
a59ae2cd49e9af8820027598d0b55603ff24a86048e0bc8a134021aec319052f
a6b64442939eaad215140b0a168bc09de27fdbfbf6bb371056edcc0c3b91a91d
a7ff9083ee98bbd50b93922966cbe03f1f1c4501a3687f4530a26f0a741af44c
a80b9b12a23449ca6e6ed25ae43ab7319b85eced109ffb319fc02cda934be79c
aba9634a99212cccfd8dfc724aa43e8210345d247e32166db34f239e3620d8ce
b0a21be5f72386119c0596c0dc0aa287d85bc463bb6f16187baf1d5ae9ae9aab
b57ac24dc489e894f41c72f612c7ce0d57bf41a809ee172cbce9538fadb1aa79
b63c856b7af82d70a7812379eb4940af61aec258cfd08e241e4878133fc831cd
bbfb6feb8779d3776fd2295c27f2973b4d48722049d5653e2ac555918a7172f1
bc9f002c66ce053ffc848b9b884b26564faffa026f4ef9ccfb615b9b01b24056
c0478def1ab61c18dd0e2918b245bd65e33fe187a008cfcf04ce3a48e0c8f45f
c2520f1c27ef043814bf859e8bae578eb293bd703472fe420335601622b2ee71
c30eeda81e2e7165571e209667ff3370030e33e21edc138f675cf611a2805b81
c328f9c2a2ef34d8e168e585f8820cf6d26c3e33129e0267a7df62d5d12ea8fd
c6f0adb1923e067bad7b2f73f7ee1bd0a518f810fd2b74309ed195a5bc5cb29e
c736f3e10bc939a6e5cd2a86c54823f0afc620e087f9ea8c8409d3bb89a2ba02
c7ae963bcdf1c3452954b0dba2465f5fab8b8c3eca0e558cde33054c8c153a4d
c9782f4b3bb42be8ce25d1b7c2d0fab37d0e35c660fe4b8739615d94867b48ce
ccf470d51082f98cac36cfb87a0f2fcae6435f6a701403d0c68b0a883e709a3e
d1ecf0d0fa0253ea9fb3bde3bb1ae303666480d6312e272e8eb4c6c70c487157
d2784c9655f4cffb997de47482fc99ad487cd8c583880899655f88bb67c734ec
d2bee030b3e94ab2629f17a80664907049025214a1503884341c71282b266a46
d7afb717fc24e2ca870d6a0cad99ca82786ec7b0aeca59b434500ea8cc2077fb
d9acdf0ca674eb17852a1cc69acb812cf1b95fbe5f8184d899b23419c293d92a
d9fc0d6580688d5802ce809f753e5f21293fa8a1afd3aa22220a651863acef3e
db25db3a719ccdf2470141f289fba5fb05302af5dcca71b8194fc024bdf3c1d6
dc41aa8d3715ecb41c05945d5ba8ab210b43620daefc23b87f1bdad34860f23c
dfe0472afdaadd8cc4ee656914fa3e0dbea76edf48d720c966278c1cfccc6202
e0270a4b5aff48d90dee048bb58aa0521626d99d744a8603b4af927ddf2a1dd2
e07f3203d3cdffdde63bb513c5303ac79de946fd7220e47f821214846d5b0e91
e1d510f01bea228c248277f361055781ada7501c901b040df323bf3d35c15a83
e218414d0602fd25d119ddd4b4fdcaec821387b5d69e8130ddbf4c45460509fe
e3a3eee3674c7cc9cea7419a7f7fba51958087e7d5e39dd203b0ceff6b009535
e4785766d06ced8e5682928d5f17c5ce8cf13f7e792b35780c794ee06c6bb6bb
e896720003edc0c847d068d5109f8f412777061be3fa3b75ee74b88aad67c0dd
e8bb1dc6c2d8604a39bdb4f8e79b6a2605ba9ade3d1c96bbd0c6709aa6eaa860
eba57ceb4503bc3e3ab32b0e90f4498cac54060f0a014bd687d3764d97cc65ba
ee61024ec21c46aa5784a937e24b79e6642f9746a40e8291c14cb887531ca761
ef62f5b2167e10ef88528018e7614b146f8c99ecd48fa1e3fed09b916091db78
f535fc4419cda83be6e8d9018f7e187c0ad03a42c85c912850d6bbeb54ade7e4
f888aea450b0cc7569890da1477efd2e587eddd53794148f12125fea3101dccd
fa194e779270157d9581dd67ba78032369b44bf22dac3a9b0c3c8d606a92bc8b
fb90d4c07201ebe2e72f2f51054963c08dce01652802b8a524608b0af7d70333
fcac599bb00ac89d664c6c7faa730c222911ccd999d6d601b810ed4434f90faa
'''.split())


def normalized(node):
    """Semantic AST fields, stable across Python 3.11-3.13 optional fields."""
    if isinstance(node, ast.AST):
        return [type(node).__name__, {name: normalized(value)
                for name, value in ast.iter_fields(node) if value is not None and value != []}]
    if isinstance(node, list):
        return [normalized(value) for value in node]
    if isinstance(node, bytes):
        return {'bytes': node.hex()}
    if node is Ellipsis or isinstance(node, complex):
        return repr(node)
    return node


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(',', ':')).encode('ascii')).hexdigest()


FIXTURE_MODULES = frozenset((
    'scripts/tests/test_real_wait_guard.py',
    'scripts/tests/test_real_wait_guard_slice2.py',
    'scripts/tests/test_real_wait_guard_slice3.py',
    'scripts/tests/test_real_wait_guard_slice4.py',
))
PROCESS_SINKS = frozenset((
    'subprocess.Popen', 'subprocess.run', 'subprocess.call',
    'subprocess.check_call', 'subprocess.check_output',
    'run_bounded', 'agentic.safeio.run_bounded',
    'installed_self_test_capture.run_bounded', 'release_self_test.run_child',
    'agentic.host_preflight.run', 'agentic.heavy_validation.run_validation',
    'agentic.heavy_validation._run_validation_at',
    'agentic.providers.github_review_host.HostDriver.run',
    'reference_runner._SubprocessRunner.launch',
    'os.system', 'os.popen',
))
PROCESS_CONSTRUCTORS = frozenset((
    'agentic.providers.github_review_host.HostDriver',
    'agentic.providers.codex_token_limiter.CodexTokenLimiter',
    'reference_runner._SubprocessRunner',
))
POLL_FORMS = {
    'select.poll.poll': 0,
    'select.epoll.poll': 0,
    'select.devpoll.poll': 0,
    'select.kqueue.control': 2,
}


def parse_program(source):
    """Ignore lexical escape warnings only while parsing inventory source."""
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', SyntaxWarning)
        warnings.simplefilter('ignore', DeprecationWarning)
        return ast.parse(source)


def wait_calls(source, module_path=None):
    """Conservative source inventory, never executing a test or its imports.

    Keep all possible import/assignment bindings: a reassignment cannot erase
    a real sleeper. Unknown timed wait/join receivers fail closed as possible
    synchronization objects, including objects passed in through parameters.
    Literal Python/shell programs reaching execution sinks, including locally
    resolved helper parameters, are parsed recursively. Dynamic generated
    programs remain outside this literal-source inventory. Callable factories
    resolve direct symbolic returns, not dynamically computed return values.
    """
    tree = parse_program(source)
    nodes = list(ast.walk(tree))
    bindings = {}

    def symbol(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = symbol(node.value)
            return parent + '.' + node.attr if parent else None
        return None

    def bind(target, values):
        name = symbol(target)
        if name is None:
            return False
        old = bindings.setdefault(name, set())
        added = values - old
        old.update(added)
        return bool(added)

    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bind(ast.Name(id=alias.asname or alias.name.split('.')[0]),
                     {alias.name if alias.asname else alias.name.split('.')[0]})
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == '*':
                    exported = {'time': ('sleep', 'monotonic', 'time', 'perf_counter',
                                         'time_ns', 'monotonic_ns', 'perf_counter_ns'),
                                'asyncio': ('sleep',),
                                'threading': ('Event', 'Condition', 'Barrier', 'Thread', 'Timer')}
                    for name in exported.get(node.module, ()):
                        bind(ast.Name(id=name), {node.module + '.' + name})
                else:
                    bind(ast.Name(id=alias.asname or alias.name),
                         {(node.module or '') + '.' + alias.name})

    def names(node):
        direct = bindings.get(symbol(node), set())
        if isinstance(node, ast.Name):
            return direct | {node.id}
        if isinstance(node, ast.Attribute):
            paths = {parent + '.' + node.attr for parent in names(node.value)}
            return direct | paths | set().union(*(bindings.get(path, set()) for path in paths))
        if isinstance(node, ast.Call):
            callees = names(node.func)
            if (callees & {'importlib.import_module', '__import__'} and node.args
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                return {node.args[0].value}
            if (isinstance(node.func, ast.Name) and node.func.id == 'getattr' and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)):
                return names(ast.Attribute(value=node.args[0], attr=node.args[1].value))
            result = {name.removesuffix('.__new__') for name in callees}
            # Resolve a local factory's direct symbolic return. Computed
            # returns stay outside this small, non-executing resolution.
            for name in callees:
                for returned in function_returns.get(name.split('.')[-1], ()):
                    if symbol(returned) is not None:
                        result |= names(returned)
            return result
        if isinstance(node, ast.Subscript):
            if isinstance(node.slice, ast.Constant) and node.slice.value == '_SubprocessRunner':
                return {'reference_runner._SubprocessRunner'}
            return names(node.value)
        return direct

    assignments = [node for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
                   and node.value is not None]
    transfers = [(target, node.value) for node in assignments
                 for target in (node.targets if isinstance(node, ast.Assign) else [node.target])]
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            positional = node.args.posonlyargs + node.args.args
            defaults = list(zip(positional[-len(node.args.defaults):], node.args.defaults)) if node.args.defaults else []
            defaults += [(arg, value) for arg, value in zip(node.args.kwonlyargs, node.args.kw_defaults)
                         if value is not None]
            transfers.extend((ast.Name(id=arg.arg), value) for arg, value in defaults)
        elif isinstance(node, ast.ClassDef):
            for statement in node.body:
                if isinstance(statement, (ast.Assign, ast.AnnAssign)) and statement.value is not None:
                    targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                    transfers.extend((ast.Attribute(value=ast.Name(id=node.name), attr=target.id), statement.value)
                                     for target in targets if isinstance(target, ast.Name))
                elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                    for alias in statement.names:
                        local = alias.asname or alias.name.split('.')[0]
                        transfers.append((ast.Attribute(value=ast.Name(id=node.name), attr=local), ast.Name(id=local)))
                elif isinstance(statement, ast.ClassDef):
                    transfers.append((ast.Attribute(value=ast.Name(id=node.name), attr=statement.name),
                                      ast.Name(id=statement.name)))
                elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    positional = statement.args.posonlyargs + statement.args.args
                    if positional:
                        transfers.append((ast.Name(id=positional[0].arg), ast.Name(id=node.name)))

    def unpack(target, value):
        if isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts):
                for item, expression in zip(target.elts, value.elts):
                    yield from unpack(item, expression)
            else:
                for item in target.elts:
                    yield from unpack(item, value)
        elif isinstance(target, ast.Starred):
            yield from unpack(target.value, value)
        else:
            yield target, value

    transfers = [pair for target, value in transfers for pair in unpack(target, value)]
    constructors = {'threading.' + kind for kind in ('Event', 'Condition', 'Barrier', 'Thread', 'Timer')}
    instances = set()
    # Each pass propagates another edge in the finite assignment graph. Only
    # relevant canonical symbols propagate, so cyclic attributes cannot grow.
    canonical = {'time', 'time.sleep', 'run_bounded', 'asyncio', 'asyncio.sleep',
                 'importlib', 'importlib.import_module', '__import__', 'select', 'select.select',
                 'selectors', 'selectors.select',
                 'threading', 'subprocess', 'os', 'os.path', 'os.path.join', 'posixpath', 'posixpath.join',
                 'ntpath', 'ntpath.join', 'str.join', 'bytes.join'} | constructors | CLOCKS
    canonical.update(kind + '.' + method for kind in constructors for method in ('wait', 'join'))
    canonical.update('subprocess.' + member for member in ('Popen', 'Popen.wait', 'run', 'call', 'check_call', 'check_output'))
    canonical.update(node.name for node in nodes if isinstance(node, ast.ClassDef))
    canonical.update(node.name for node in nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    canonical.update(PROCESS_SINKS | {'exec', 'builtins.exec', 'socket', 'socket.socket',
                                    'socket.socketpair', 'socket.fromfd', 'socket.fromshare',
                                    'socket.setdefaulttimeout'})
    canonical.update(PROCESS_CONSTRUCTORS)
    canonical.update(POLL_FORMS)
    canonical.update(form.rsplit('.', 1)[0] for form in POLL_FORMS)
    function_returns = {}
    for function in nodes:
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function_returns.setdefault(function.name, []).extend(
                returned.value for returned in ast.walk(function)
                if isinstance(returned, ast.Return) and returned.value is not None)
    # Monotone propagation over this finite canonical set reaches a fixed point;
    # no arbitrary depth cutoff can discard an unresolved wait binding.
    while True:
        changed = False
        for target, value in transfers:
            candidates = names(value)
            if isinstance(value, ast.Call):
                for name in names(value.func):
                    for returned in function_returns.get(name.split('.')[-1], ()):
                        candidates |= names(returned) & PROCESS_CONSTRUCTORS
            # Containers, wrappers and otherwise unresolved transformations
            # cannot erase a callable originating at a real wait.
            for child in ast.walk(value):
                if isinstance(child, (ast.Name, ast.Attribute)):
                    candidates |= {name for name in names(child)
                                   if name in {'time.sleep', 'asyncio.sleep'} or name.endswith(('.wait', '.join'))}
            values = candidates & canonical
            if any(name.endswith('.run_bounded') for name in candidates):
                values.add('run_bounded')
            if any(name.endswith('.select') and name != 'select.select' for name in candidates):
                values.add('selectors.select')
            values |= {'possible-threading.' + method for method in ('wait', 'join')
                       if any(name.endswith('.' + method) and name not in canonical for name in candidates)}
            changed = bind(target, values) or changed
            if ((isinstance(value, ast.Call) and names(value.func) & constructors)
                    or symbol(value) in instances):
                if symbol(target) not in instances:
                    instances.add(symbol(target))
                    changed = True
        if not changed:
            break

    string_symbols = set()
    for assignment in assignments:
        value = assignment.value
        if (isinstance(value, ast.Constant) and isinstance(value.value, (str, bytes))
                or isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == 'chr'):
            for target in (assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]):
                string_symbols.add(symbol(target))

    scopes = {}
    parents = {}

    def scope(node, enclosing=()):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            enclosing += (node.name,)
        scopes[id(node)] = '.'.join(enclosing) or '<module>'
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
            scope(child, enclosing)

    scope(tree)
    calls = []
    sleep_nodes = set()

    def emit(node, form):
        # The control envelope is part of a site: moving an admitted sleeper
        # into a loop or a different branch must not reuse its old exception.
        context = []
        child = node
        parent = parents.get(id(child))
        while parent is not None:
            branch = next((field for field, value in ast.iter_fields(parent)
                           if value is child or isinstance(value, list) and any(item is child for item in value)), '')
            siblings = getattr(parent, branch, None)
            if isinstance(child, ast.stmt) and isinstance(siblings, list):
                context.append(['statement', branch, next(index for index, item in enumerate(siblings) if item is child)])
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                break
            if isinstance(parent, (ast.If, ast.While, ast.IfExp)):
                context.append([type(parent).__name__, branch, normalized(parent.test)])
            elif isinstance(parent, (ast.For, ast.AsyncFor)):
                context.append([type(parent).__name__, branch, normalized(parent.target), normalized(parent.iter)])
            elif isinstance(parent, (ast.With, ast.AsyncWith)):
                context.append([type(parent).__name__, normalized(parent.items)])
            elif isinstance(parent, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                context.append([type(parent).__name__, normalized(parent.generators)])
            elif isinstance(parent, (ast.Try, ast.ExceptHandler)):
                context.append([type(parent).__name__, branch])
            child, parent = parent, parents.get(id(parent))
        calls.append(dict(function=scopes[id(node)], form=form,
                          fingerprint=digest([normalized(node), context]),
                          call=ast.unparse(node), line=node.lineno))

    def timed(node, unbound=False):
        for keyword in node.keywords:
            if keyword.arg in ('timeout', None):
                return not isinstance(keyword.value, ast.Constant) or keyword.value.value is not None
        position = int(unbound)
        if any(isinstance(arg, ast.Starred) for arg in node.args):
            return True
        return (len(node.args) > position and
                (not isinstance(node.args[position], ast.Constant)
                 or node.args[position].value is not None))

    def positive_timeout(node, position=0):
        values = [item.value for item in node.keywords if item.arg in ('timeout', None)]
        if not values:
            values = node.args[position:position + 1]
        return any(not isinstance(value, ast.Constant)
                   or value.value is not None and value.value != 0 for value in values)

    # Socket identities stay distinct (not merely all instances of socket.socket).
    # Follow simple object/method aliases within their lexical scope. Constructors
    # and socketpair unpacking create separate origins for each assigned symbol.
    socket_bindings = {}
    for assignment in assignments:
        for target in (assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]):
            for item, value in unpack(target, assignment.value):
                socket_bindings.setdefault((scopes[id(assignment)], symbol(item)), []).append(value)

    def socket_names(expression, enclosing, visited=None):
        name = symbol(expression)
        if name is None:
            return set()
        identity = (enclosing, name)
        visited = set() if visited is None else visited
        if identity in visited:
            return {identity}
        visited.add(identity)
        results = {identity}
        for value in socket_bindings.get(identity, ()):
            if isinstance(value, (ast.Name, ast.Attribute)):
                results |= socket_names(value, enclosing, visited)
        if isinstance(expression, ast.Attribute):
            results |= {(owner, receiver + '.' + expression.attr)
                        for owner, receiver in socket_names(expression.value, enclosing, visited)}
        return results

    socket_timeouts = []
    socket_setters = []
    default_timeouts = []
    for node in nodes:
        if isinstance(node, ast.Call):
            if 'socket.setdefaulttimeout' in names(node.func):
                default_timeouts.append(node)
            receivers = {(owner, name.removesuffix('.settimeout'))
                         for owner, name in socket_names(node.func, scopes[id(node)])
                         if name.endswith('.settimeout')}
            if receivers:
                socket_setters.append((node, receivers))
                if positive_timeout(node):
                    socket_timeouts.append((node, receivers))

    def before(first, second):
        return (first.lineno, first.col_offset) < (second.lineno, second.col_offset)

    inherited_timeouts = []
    for assignment in assignments:
        for target in (assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]):
            for item, value in unpack(target, assignment.value):
                if not isinstance(value, ast.Call) or not names(value.func) & {
                        'socket.socket', 'socket.socketpair', 'socket.fromfd', 'socket.fromshare'}:
                    continue
                enclosing = scopes[id(assignment)]
                defaults = [setup for setup in default_timeouts
                            if scopes[id(setup)] == enclosing and before(setup, value)]
                # Module initialization precedes test execution, even when
                # its default setter appears below the function definition.
                # A same-scope setter before construction takes precedence.
                if not defaults and enclosing != '<module>':
                    defaults = [setup for setup in default_timeouts
                                if scopes[id(setup)] == '<module>']
                if defaults:
                    setup = max(defaults, key=lambda call: (call.lineno, call.col_offset))
                    if positive_timeout(setup):
                        inherited_timeouts.append((setup, value, (enclosing, symbol(item))))

    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        resolved = names(node.func)
        for form, position in POLL_FORMS.items():
            if form in resolved and positive_timeout(node, position):
                emit(node, form)
        if any(name.endswith('.select') for name in resolved):
            native = 'select.select' in resolved
            if positive_timeout(node, 3 if native else 0):
                emit(node, 'select.select' if native else 'selectors.select')
        operations = socket_names(node.func, scopes[id(node)])
        setups = [setup for setup, receivers in socket_timeouts
                  if (setup.lineno, setup.col_offset) < (node.lineno, node.col_offset) and any(
                      (owner, receiver + '.' + operation) in operations
                      for owner, receiver in receivers
                      for operation in ('recv', 'recv_into', 'recvfrom', 'recvfrom_into',
                                        'recvmsg', 'recvmsg_into', 'accept', 'connect', 'connect_ex'))]
        for setup, creation, receiver in inherited_timeouts:
            owner, name = receiver
            if (before(creation, node) and any(
                    (owner, name + '.' + operation) in operations
                    for operation in ('recv', 'recv_into', 'recvfrom', 'recvfrom_into',
                                      'recvmsg', 'recvmsg_into', 'accept', 'connect', 'connect_ex'))
                    and not any(receiver in receivers and before(setter, node)
                                for setter, receivers in socket_setters)):
                setups.append(setup)
        if setups:
            emit(node, 'socket.timeout-operation')
            calls[-1]['fingerprint'] = digest([calls[-1]['fingerprint'],
                                              [normalized(setup) for setup in setups]])
        if isinstance(node.func, (ast.Call, ast.Subscript, ast.IfExp, ast.Lambda)):
            for child in ast.walk(node.func):
                resolved |= {name for name in names(child)
                             if name in {'time.sleep', 'asyncio.sleep'} or name.endswith(('.wait', '.join'))}
        for sleeper in ('time.sleep', 'asyncio.sleep'):
            if sleeper in resolved:
                emit(node, sleeper)
                sleep_nodes.add(id(node))
        for method, classes in (('wait', ('Event', 'Condition', 'Barrier')),
                                ('join', ('Thread', 'Timer'))):
            matches = [kind for kind in classes if 'threading.' + kind + '.' + method in resolved]
            unbound = (isinstance(node.func, ast.Attribute)
                       and not isinstance(node.func.value, ast.Call)
                       and symbol(node.func.value) not in instances
                       and bool(names(node.func.value) & constructors))
            if matches and timed(node, unbound):
                emit(node, 'threading.' + matches[0] + '.' + method)
            elif not matches and any(name.endswith('.' + method) for name in resolved) and timed(node):
                # String/path joins and subprocess waits are distinguishable
                # when their receiver/argument is explicit; unknown objects
                # remain reviewable rather than an alias escape hatch.
                if method == 'join' and (resolved & {'os.path.join', 'posixpath.join', 'ntpath.join', 'str.join', 'bytes.join'}
                        or isinstance(node.func, ast.Attribute) and symbol(node.func.value) in string_symbols):
                    continue
                if method == 'join' and node.args and isinstance(node.args[0], (ast.List, ast.Tuple, ast.GeneratorExp,
                                                                              ast.ListComp, ast.SetComp)):
                    continue
                if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Constant):
                    continue
                if any(name.startswith('subprocess.') for name in resolved):
                    continue
                emit(node, 'possible-threading.' + method)

    # Detect clocks in loop conditions and bodies, including a condition variable
    # assigned from a clock expression. Sleeps retain their own exact entries;
    # polling rows record the complete loop and its overall cost separately.
    clock_symbols = set()
    dependencies = {}

    def direct_clock(node):
        return (isinstance(node, ast.Call) and
                bool(names(node.func) & CLOCKS))

    for node in assignments:
        descendants = list(ast.walk(node.value))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target]):
            name = symbol(target)
            if name is not None:
                dependencies.setdefault(name, set()).update(filter(None, map(symbol, descendants)))
                if any(direct_clock(child) for child in descendants):
                    clock_symbols.add(name)
    while True:
        reached = {name for name, dependencies_ in dependencies.items() if dependencies_ & clock_symbols}
        if reached <= clock_symbols:
            break
        clock_symbols.update(reached)

    for node in nodes:
        if isinstance(node, (ast.While, ast.For, ast.AsyncFor)):
            condition = node.test if isinstance(node, ast.While) else node.iter
            conditions = [node if isinstance(node, ast.While) else condition]
            conditions.extend(child.test for child in ast.walk(node) if isinstance(child, (ast.If, ast.Assert)))
            # A for-loop can poll readiness, then assert its deadline in any
            # body expression. Inspect that body when it has an exit belonging
            # to this loop (not a nested loop or helper's exit). Finite samples
            # and timing measurements without conditional exits are not polls.
            for child in ast.walk(node):
                if not isinstance(child, (ast.Break, ast.Return, ast.Raise)):
                    continue
                parent = parents.get(id(child))
                while parent is not None and parent is not node:
                    if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        break
                    if isinstance(child, ast.Break) and isinstance(parent, (ast.For, ast.AsyncFor, ast.While)):
                        break
                    parent = parents.get(id(parent))
                if parent is node:
                    conditions.append(node)
                    break
            if (isinstance(condition, ast.Call) and 'iter' in names(condition.func)
                    and len(condition.args) == 2):
                conditions.append(node)
            if any(direct_clock(child) or symbol(child) in clock_symbols
                   for test in conditions for child in ast.walk(test)):
                emit(node, 'polling-loop')

    literal_bindings = {}
    for assignment in assignments:
        for target in (assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]):
            for item, value in unpack(target, assignment.value):
                literal_bindings.setdefault((scopes[id(assignment)], symbol(item)), []).append(value)

    def literal_values(expression, environment, visited=frozenset()):
        """Resolve assignments and actual helper parameters, retaining argv shape."""
        marker = (id(expression), id(environment))
        if marker in visited:
            return
        visited = visited | {marker}
        if isinstance(expression, ast.Name):
            enclosing = scopes[id(expression)]
            while True:
                identity = (enclosing, expression.id)
                if identity in environment:
                    value, caller = environment[identity]
                    yield from literal_values(value, caller, visited)
                    return
                values = literal_bindings.get(identity)
                if values is not None:
                    for value in values:
                        yield from literal_values(value, environment, visited)
                    return
                if enclosing == '<module>':
                    break
                enclosing = enclosing.rpartition('.')[0] or '<module>'
        elif isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add):
            yield from literal_values(expression.left, environment, visited)
            yield from literal_values(expression.right, environment, visited)
            return
        elif isinstance(expression, ast.IfExp):
            yield from literal_values(expression.body, environment, visited)
            yield from literal_values(expression.orelse, environment, visited)
            return
        elif isinstance(expression, ast.Call):
            if names(expression.func) & {'agentic.canonical.canonical', 'json.dumps', 'json.loads'}:
                for argument in expression.args[:1]:
                    yield from literal_values(argument, environment, visited)
                return
            resolved = local_functions(expression)
            if resolved:
                for identity in resolved:
                    if ('return', identity) in visited:
                        continue
                    function = functions[identity]
                    local = helper_environment(expression, function, identity, environment)
                    for returned in body_nodes(function):
                        if isinstance(returned, ast.Return) and returned.value is not None:
                            yield from literal_values(returned.value, local, visited | {('return', identity)})
                return
        yield expression, environment

    def strings(expression, environment):
        return {value.value for value, _ in literal_values(expression, environment)
                if isinstance(value, ast.Constant) and isinstance(value.value, str)}

    def executable_name(value):
        return value.replace(chr(92), '/').rsplit('/', 1)[-1].lower().removesuffix('.exe')

    def command_programs(parts):
        """Only command payload positions are source; other argv is inert data."""
        if not parts:
            return set()
        executable = executable_name(parts[0]) if isinstance(parts[0], str) else 'python'
        if re.fullmatch(r'(?:python(?:\d+(?:\.\d+)*)?|pypy\d*)', executable):
            flags = ('-c',)
            shell = False
        elif executable in ('sh', 'bash', 'dash', 'zsh', 'ksh', 'cmd', 'powershell', 'pwsh'):
            flags = ('-c', '/c', '-command')
            shell = True
        elif executable in ('sleep', 'timeout', 'start-sleep') and all(isinstance(part, str) for part in parts):
            return {('shell', shlex.join(part for part in parts))}
        else:
            return set()
        for index, part in enumerate(parts[:-1]):
            if isinstance(part, str) and part.lower() in flags:
                payload = parts[index + 1]
                if not isinstance(payload, str):
                    return set()
                result = {('shell' if shell else 'python', payload)}
                if not shell:
                    # A literal argv item is code only when the parent program
                    # forwards that sys.argv slot into another execution sink.
                    try:
                        payload_tree = parse_program(payload)
                    except (SyntaxError, ValueError, UnicodeError):
                        payload_tree = ast.Module(body=[], type_ignores=[])
                    for call in ast.walk(payload_tree):
                        if not isinstance(call, ast.Call) or not call.args:
                            continue
                        target = ast.unparse(call.func)
                        if target == 'exec':
                            forwarded = [call.args[0]]
                        elif target in PROCESS_SINKS and isinstance(call.args[0], (ast.List, ast.Tuple)):
                            elements = call.args[0].elts
                            forwarded = [elements[offset + 1] for offset, flag in enumerate(elements[:-1])
                                         if isinstance(flag, ast.Constant) and flag.value == '-c']
                        else:
                            continue
                        for argument in forwarded:
                            if isinstance(argument, ast.Starred):
                                argument = argument.value
                            slot = (argument.slice.lower if isinstance(argument, ast.Subscript)
                                    and isinstance(argument.slice, ast.Slice)
                                    else argument.slice if isinstance(argument, ast.Subscript) else None)
                            if (isinstance(argument, ast.Subscript) and ast.unparse(argument.value) == 'sys.argv'
                                    and isinstance(slot, ast.Constant)
                                    and type(slot.value) is int and slot.value > 0):
                                offset = index + 1 + slot.value
                                if offset < len(parts) and isinstance(parts[offset], str):
                                    result.add(('python', parts[offset]))
                if shell:
                    tail = parts[index + 1:]
                    if all(isinstance(item, str) for item in tail):
                        result.add(('shell', shlex.join(part for part in tail)))
                    try:
                        result |= command_programs(shlex.split(payload))
                    except ValueError:
                        pass
                return result
        return set()

    def launch_programs(expression, environment, implicit_python=False):
        programs = set()
        for value, caller in literal_values(expression, environment):
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                # Shell strings may contain multiple commands. Do not interpret
                # arbitrary shell arguments as Python source.
                programs.add(('shell', value.value))
                try:
                    programs |= command_programs(shlex.split(value.value))
                except ValueError:
                    pass
            elif isinstance(value, (ast.List, ast.Tuple)):
                alternatives = [[]]
                items = []
                for item in value.elts:
                    if isinstance(item, ast.Starred):
                        spread = item.value
                        if (isinstance(spread, ast.Call) and symbol(spread.func) == 'map'
                                and len(spread.args) == 2 and symbol(spread.args[0]) == 'str'):
                            spread = spread.args[1]
                        for sequence, context in literal_values(spread, caller):
                            if isinstance(sequence, (ast.List, ast.Tuple)):
                                items.extend((child, context) for child in sequence.elts)
                    else:
                        items.append((item, caller))
                for item, context in items:
                    options = strings(item, context)
                    if not options and 'sys.executable' in names(item):
                        options = {'python'}
                    alternatives = [prefix + [option] for prefix in alternatives
                                    for option in (options or {None})]
                for argv in alternatives:
                    programs |= command_programs((['python'] if implicit_python else []) + argv)
            elif isinstance(value, ast.Dict):
                for key_, item in zip(value.keys, value.values):
                    if isinstance(key_, ast.Constant) and key_.value in ('argv', 'partitions'):
                        programs |= launch_programs(item, caller)
            elif isinstance(value, ast.Starred):
                programs |= launch_programs(value.value, caller)
        # Structured command plans carry a sequence of partition dictionaries.
        for value, caller in literal_values(expression, environment):
            if isinstance(value, (ast.List, ast.Tuple)):
                for item in value.elts:
                    for child, context in literal_values(item, caller):
                        if isinstance(child, ast.Dict):
                            programs |= launch_programs(child, context)
        return programs

    functions = {scopes[id(node)]: node for node in nodes
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def local_functions(node):
        found = set()
        for name in names(node.func):
            enclosing = scopes[id(node)]
            while True:
                qualified = name if enclosing == '<module>' else enclosing + '.' + name
                if qualified in functions:
                    found.add(qualified)
                    break
                if enclosing == '<module>':
                    break
                enclosing = enclosing.rpartition('.')[0] or '<module>'
        return found

    def body_nodes(function):
        def visit(node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                return
            yield node
            for child in ast.iter_child_nodes(node):
                yield from visit(child)
        for statement in function.body:
            yield from visit(statement)

    def helper_environment(node, function, identity, environment):
        parameters = function.args.posonlyargs + function.args.args
        if (parameters and parameters[0].arg in ('self', 'cls')
                and isinstance(node.func, ast.Attribute)):
            parameters = parameters[1:]
        actuals = {parameter.arg: (value, environment)
                   for parameter, value in zip(parameters, node.args)}
        actuals.update({item.arg: (item.value, environment) for item in node.keywords
                        if item.arg is not None})
        if function.args.vararg:
            actuals[function.args.vararg.arg] = (ast.Tuple(elts=node.args[len(parameters):]), environment)
        defaults = dict(zip((function.args.posonlyargs + function.args.args)[-len(function.args.defaults):],
                            function.args.defaults)) if function.args.defaults else {}
        defaults.update({parameter: value for parameter, value
                         in zip(function.args.kwonlyargs, function.args.kw_defaults) if value is not None})
        for parameter, value in defaults.items():
            actuals.setdefault(parameter.arg, (value, environment))
        local = dict(environment)
        local.update({(identity, parameter): value for parameter, value in actuals.items()})
        return local

    executable_files = set()
    for node in nodes:
        if isinstance(node, ast.Call) and names(node.func) & PROCESS_CONSTRUCTORS:
            for argument in [*node.args, *(item.value for item in node.keywords)]:
                for command in ast.walk(argument):
                    if (isinstance(command, (ast.List, ast.Tuple)) and command.elts
                            and 'sys.executable' in names(command.elts[0])):
                        executable_files.update(symbol(child) for item in command.elts[1:]
                                                for child in ast.walk(item) if isinstance(child, ast.Attribute))

    def sink_programs(node, environment, visited=frozenset()):
        resolved = names(node.func)
        position = int('agentic.providers.github_review_host.HostDriver.run' in resolved)
        arguments = node.args[position:position + 1] or [item.value for item in node.keywords
                     if item.arg in ('args', 'command', 'source', 'plan_raw')]
        programs = set()
        if resolved & {'exec', 'builtins.exec'}:
            for argument in arguments:
                programs |= {('python', value) for value in strings(argument, environment)}
        elif resolved & PROCESS_SINKS or any(name.endswith('.run_bounded') for name in resolved):
            for argument in arguments:
                programs |= launch_programs(argument, environment, implicit_python=bool(position))
        elif (isinstance(node.func, ast.Attribute) and node.func.attr == 'write_text'
              and symbol(node.func.value) in executable_files):
            for argument in arguments:
                programs |= {('python', value) for value in strings(argument, environment)}
        else:
            for identity in local_functions(node) - visited:
                function = functions[identity]
                local = helper_environment(node, function, identity, environment)
                for call in body_nodes(function):
                    if isinstance(call, ast.Call):
                        programs |= sink_programs(call, local, visited | {identity})
        return programs

    # Only these fixture APIs in the four exact guard modules may carry inert
    # probe source. Direct execution sinks and wait statements stay inspected.
    fixture_apis = {'wait_calls', 'assert_injection', 'assert_probes', 'assert_forms'}
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        if (module_path in FIXTURE_MODULES
                and any(name.split('.')[-1] in fixture_apis for name in names(node.func))):
            continue
        for language, program in sorted(sink_programs(node, {})):
            child_rows = shell_wait_calls(program) if language == 'shell' else []
            try:
                if language == 'python':
                    child_rows += wait_calls(program)
            except (SyntaxError, ValueError, UnicodeError):
                pass
            if not child_rows:
                continue
            emit(node, 'child-program')
            site = calls.pop()
            for row in child_rows:
                calls.append(dict(row, function=site['function'] + '.<child>.' + row['function'],
                                  fingerprint=digest([site['fingerprint'], program, row['fingerprint']]),
                                  line=node.lineno, child_line=row['line']))
    return sorted(calls, key=lambda row: (row['line'], row['form']))


def shell_wait_calls(source):
    """Inspect literal shell commands without launching a shell or child."""
    rows = []
    for line, text in enumerate(source.splitlines(), 1):
        for command in re.split(r';|&&|\|\||[|&]', text):
            try:
                parts = shlex.split(command)
            except ValueError:
                continue
            if not parts:
                continue
            executable = parts[0].replace(chr(92), '/').rsplit('/', 1)[-1].lower().removesuffix('.exe')
            if executable not in ('sleep', 'timeout', 'start-sleep'):
                continue
            arguments = parts[1:]
            if arguments and arguments[0].lower() in ('/t', '-seconds', '-milliseconds', '-s', '-m'):
                arguments = arguments[1:]
            if not arguments:
                continue
            duration = re.fullmatch(r'([+]?(?:\d+(?:\.\d*)?|\.\d+))([smhd]?)', arguments[0])
            if duration is None or float(duration[1]) <= 0:
                continue
            form = 'shell.' + ('Start-Sleep' if executable == 'start-sleep' else executable)
            rows.append(dict(function='<module>', form=form, fingerprint=digest([form, command]),
                             call=command.strip(), line=line))
    return rows


def inventory(root, scanned_roots=None):
    rows = []
    for directory in TEST_ROOTS:
        if not (root / directory).is_dir():
            raise ValueError('Missing CI test root: ' + directory)
        if scanned_roots is not None:
            scanned_roots.append(directory)
        for path in sorted((root / directory).rglob('*.py')):
            for row in wait_calls(path.read_text(encoding='utf-8'), path.relative_to(root).as_posix()):
                rows.append(dict(path=path.relative_to(root).as_posix(), **row))
    return rows


def review_identity(section, row):
    return digest([section, *key(row)])


def reviewed_rows(document):
    if set(document) != {'base', 'DESIGNED', 'BASELINE'} or document['base'] != BASE:
        raise ValueError('Expected the frozen comparison base and both review sections')
    rows, identities = [], Counter()
    for section in ('DESIGNED', 'BASELINE'):
        if not isinstance(document[section], list):
            raise ValueError('Review sections must be lists')
        for row in document[section]:
            if not row.get('justification', '').strip() or '\n' in row['justification']:
                raise ValueError('Every exception needs a one-line justification')
            if section == 'BASELINE':
                if (type(row.get('estimated_seconds')) not in (int, float)
                        or row['estimated_seconds'] < 0 or row.get('conversion') not in ('logical clock', 'event', 'fake')
                        or not row.get('cost_basis', '').strip()):
                    raise ValueError('Every baseline entry needs a cost, basis and conversion')
            identities[review_identity(section, row)] += 1
            rows.append(row)
    if identities - REVIEWED_IDENTITIES:
        raise ValueError('Exceptions may only shrink; new identities/counts need independent review')
    baseline = Counter(review_identity('BASELINE', row) for row in document['BASELINE'])
    if baseline != Counter(BASELINE_SEAL):
        raise ValueError('BASELINE may only shrink with its seal; JSON and seal must agree exactly')
    return rows


def key(row):
    return tuple(row[field] for field in ('path', 'function', 'form', 'fingerprint'))


def compare(actual, expected):
    observed = Counter(map(key, actual))
    reviewed = Counter(map(key, expected))
    return {'unreviewed': list((observed - reviewed).elements()),
            'stale': list((reviewed - observed).elements())}


class RealWaitGuardTests(unittest.TestCase):
    def assert_injection(self, source, forms):
        rows = [dict(path='scripts/tests/test_injected.py', **row)
                for row in wait_calls(source)]
        self.assertCountEqual(forms, [row['form'] for row in rows])
        self.assertEqual(len(forms), len(compare(rows, [])['unreviewed']))
        self.assertEqual({'unreviewed': [], 'stale': []}, compare(rows, rows))
        self.assertEqual(len(forms), len(compare([], rows)['stale']))

    def test_time_sleep_and_import_aliases(self):
        for imports, call in (('import time', 'time.sleep(.1)'),
                              ('import time as t', 't.sleep(.1)'),
                              ('from time import sleep as s', 's(.1)'),
                              ('import time\ns = time.sleep', 's(.1)')):
            with self.subTest(call=call):
                self.assert_injection(imports + '\n' + call, ['time.sleep'])

    def test_event_wait(self):
        self.assert_injection('import threading\ne = threading.Event()\ne.wait(1)',
                              ['threading.Event.wait'])

    def test_condition_wait(self):
        self.assert_injection('from threading import Condition as C\nc = C()\nc.wait(timeout=1)',
                              ['threading.Condition.wait'])

    def test_thread_join(self):
        self.assert_injection('import threading as t\nw = t.Thread()\nw.join(timeout=1)',
                              ['threading.Thread.join'])

    def test_asyncio_sleep(self):
        self.assert_injection('from asyncio import sleep as s\nasync def work():\n await s(1)',
                              ['asyncio.sleep'])

    def test_polling_loop(self):
        for clock in ('monotonic', 'time'):
            self.assert_injection('import time as t\nfrom time import sleep as s\n'
                                  f'deadline = t.{clock}() + 2\n'
                                  f'while t.{clock}() < deadline:' '\n s(.01)',
                                  ['time.sleep', 'polling-loop'])

    def test_duplicate_call_does_not_reuse_an_exception(self):
        rows = [dict(path='scripts/tests/test_injected.py', **row)
                for row in wait_calls('import time\ntime.sleep(1)\ntime.sleep(1)')]
        self.assertEqual(1, len(compare(rows, rows[:1])['unreviewed']))


    def test_shipped_calls_have_exact_reviewed_entries(self):
        document = json.loads(ALLOWLIST.read_text(encoding='utf-8'))
        scanned = []
        self.assertEqual({'unreviewed': [], 'stale': []},
                         compare(inventory(ROOT, scanned_roots=scanned), reviewed_rows(document)))
        self.assertEqual(set(TEST_ROOTS), set(scanned))

    def test_baseline_can_shrink_but_cannot_grow_or_move_sections(self):
        document = json.loads(ALLOWLIST.read_text(encoding='utf-8'))
        reduced = json.loads(json.dumps(document))
        removed = reduced['BASELINE'].pop()
        full_count = len(reviewed_rows(document))
        with patch(__name__ + '.BASELINE_SEAL', BASELINE_SEAL - {review_identity('BASELINE', removed)}):
            self.assertEqual(full_count - 1, len(reviewed_rows(reduced)))
        for mutation in ('new', 'duplicate', 'move'):
            changed = json.loads(json.dumps(document))
            if mutation == 'new':
                changed['BASELINE'][0]['fingerprint'] = '0' * 64
            elif mutation == 'duplicate':
                changed['BASELINE'].append(changed['BASELINE'][0])
            else:
                changed['DESIGNED'].append(changed['BASELINE'].pop())
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'only shrink'):
                reviewed_rows(changed)

    def test_baseline_requires_cost_conversion_and_justification(self):
        for field, value in (('estimated_seconds', -1), ('estimated_seconds', True),
                             ('conversion', 'leave it'), ('cost_basis', ''), ('justification', '')):
            document = json.loads(ALLOWLIST.read_text(encoding='utf-8'))
            document['BASELINE'][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                reviewed_rows(document)

    def test_identity_binds_path_function_form_and_semantics_not_lines(self):
        row = dict(path='scripts/tests/test_injected.py',
                   **wait_calls('import time\ndef work():\n time.sleep(1)')[0])
        shifted = dict(row, line=999)
        self.assertEqual({'unreviewed': [], 'stale': []}, compare([shifted], [row]))
        for field, value in (('path', '.agentic/tests/test_injected.py'), ('function', 'other'),
                             ('form', 'asyncio.sleep'), ('fingerprint', '0' * 64)):
            with self.subTest(field=field):
                result = compare([dict(row, **{field: value})], [row])
                self.assertEqual(1, len(result['unreviewed']))
                self.assertEqual(1, len(result['stale']))
        changed = dict(path=row['path'], **wait_calls('import time\ndef work():\n time.sleep(2)')[0])
        self.assertNotEqual(row['fingerprint'], changed['fingerprint'])

    def test_method_and_object_aliases(self):
        self.assert_injection('from threading import Event as E\ne = E()\nother = e\n'
                              'pause = other.wait\npause(1)', ['threading.Event.wait'])
        self.assert_injection('def work(event):\n pause = event.wait\n pause(timeout=1)',
                              ['possible-threading.wait'])
        self.assert_injection('import threading as t\nw = t.Thread()\n'
                              'other = w\njoiner = other.join\njoiner(1)', ['threading.Thread.join'])

    def test_unbound_methods_and_constructor_receivers(self):
        self.assert_injection('import threading as t\nt.Event.wait(event, timeout=1)',
                              ['threading.Event.wait'])
        self.assert_injection('from threading import Thread as T\nT.join(worker, 1)',
                              ['threading.Thread.join'])
        self.assert_injection('import threading as t\nt.Condition().wait(1)',
                              ['threading.Condition.wait'])

    def test_alias_reassignment_cannot_hide_a_sleeper(self):
        self.assert_injection('from time import sleep as s\npause = s\npause = fake\npause(1)',
                              ['time.sleep'])
        self.assert_injection('import asyncio as a\npause = a.sleep\nasync def run():\n await pause(1)',
                              ['asyncio.sleep'])

    def test_polling_clock_in_assertion_or_conditional(self):
        for check in ('assert t.monotonic() < deadline',
                      'if t.time() > deadline: break', 'self.assertLess(t.monotonic(), deadline)'):
            source = 'import time as t\nwhile not ready():\n ' + check + '\n t.sleep(.01)'
            with self.subTest(check=check):
                self.assert_injection(source, ['time.sleep', 'polling-loop'])

    def test_untimed_waits_path_joins_and_logical_sleepers_are_not_real_waits(self):
        source = ('import threading as t\nimport os as native\nimport subprocess as sp\n'
                  'e = t.Event()\nw = t.Thread()\ne.wait()\ne.wait(None)\nw.join()\n'
                  'native.path.join("a", "b")\nseparator = chr(92)\nseparator.join(parts)\n'
                  'child = sp.Popen(argv)\nchild.wait(timeout=1)\nclock.sleep(1)')
        self.assert_injection(source, [])

    def test_optional_empty_ast_fields_do_not_change_fingerprint(self):
        first = ast.parse('time.sleep(1)').body[0].value
        second = ast.parse('time.sleep(1)').body[0].value
        second.synthetic_empty = []
        second._fields += ('synthetic_empty',)
        self.assertEqual(digest(normalized(first)), digest(normalized(second)))


    def test_star_import_aliases_cannot_hide_waits(self):
        for source, form in (
                ('from time import *\nsleep(1)', 'time.sleep'),
                ('from asyncio import *\nasync def work():\n await sleep(1)', 'asyncio.sleep'),
                ('from threading import *\ne = Event()\ne.wait(1)', 'threading.Event.wait')):
            with self.subTest(form=form):
                self.assert_injection(source, [form])

    def test_moving_a_call_into_a_loop_or_branch_needs_new_review(self):
        original = wait_calls('import time\ndef work():\n time.sleep(1)')[0]
        for body in ('for _ in range(2):\n  time.sleep(1)',
                     'if ready:' '\n  time.sleep(1)'):
            moved = wait_calls('import time\ndef work():\n ' + body)[0]
            with self.subTest(body=body):
                self.assertNotEqual(original['fingerprint'], moved['fingerprint'])
                self.assertEqual(original['function'], moved['function'])


if __name__ == '__main__':
    unittest.main()
