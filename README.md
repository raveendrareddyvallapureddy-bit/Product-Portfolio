# BankVision AI

Face checks for JLG and SHG group lending: a member's photo against the group photo, and one group photo against another (for example CGT/GRT against disbursement). Faces that don't match, are missing or are new are marked for a credit reviewer. Nothing is approved or rejected automatically.

Live site: https://raveendrareddyvallapureddy-bit.github.io/Product-Portfolio/

This repository is the website. The demo runs entirely in the visitor's browser with ONNX Runtime Web; photos are never uploaded. The service itself (API, bank deployment, approval controls) is not in this repository.

Open components: YuNet (MIT) and SFace (Apache-2.0) from OpenCV Zoo, ONNX Runtime Web (MIT). Licence texts are in `licenses/`. The model is under evaluation and not approved for lending decisions. Sample photos show synthetic people.

© 2026 Raveendra Reddy V.
