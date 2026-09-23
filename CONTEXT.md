# Patent review

This context defines how user requests, materials, citations, and evidence relate during patent review.

## Request and evidence

**Task obligation**:
A concrete item of work the user has asked the review team to perform. Its fulfillment is recorded separately from whether the available evidence supports a determinate conclusion.
_Avoid_: coverage status

**Evidence readiness**:
The state in which the identity, publication timing, full text, and analysis needed for a particular conclusion have been verified. A request can be fulfilled by explaining that evidence remains insufficient.
_Avoid_: task completion

**Full review**:
A review that requires new evidence, a search, or a user's choice because the applicable claims or evidence cannot be determined reliably.
_Avoid_: automatic follow-up

## Materials and citations

**Material source**:
The exact user-supplied or retrieved item from which information originates. Its provenance is independent of the purposes for which the item is used.
_Avoid_: evidence identity

**Material purpose**:
The review question for which a material is used. One exact source may serve more than one purpose; a purpose alone does not establish evidence status.
_Avoid_: source type

**Citation candidate**:
A reference to a publication preserved with its exact source location and original quotation, pending verification of the publication's identity.
_Avoid_: verified prior art

**Disposition**:
The recorded decision to proceed with, mark as duplicate, mark as irrelevant, exclude as out of scope, or leave unresolved a material or citation candidate.
_Avoid_: silent omission

**Public availability date**:
The verified date on which the cited document became publicly accessible. A source's capture time, file time, or citation text is not a substitute.
_Avoid_: retrieval date

## Claim and amendment analysis

**Exact recomposition**:
Combining already-analyzed dependent limitations without adding or changing a technical feature or relationship. Feature and Compare may be reused; Judge must assess the new combination.
_Avoid_: semantic change

**Semantic change**:
A modification that adds a feature or relationship, changes scope, removes a necessary feature, or cannot be projected from the prior analysis without alteration. Re-run Feature, Compare, and Judge.
_Avoid_: exact recomposition

**Route target**:
The selected Feature scope still awaiting evidence in the active retrieval route. It limits Search's legal target without requiring every feature to appear as a query term.
_Avoid_: mandatory query term

**Retrieval target**:
A route target chosen for its ability to distinguish the technical solution and actually used in a query. Leaving a feature out does not show that it was searched, covered, or legally irrelevant.
_Avoid_: claim feature

**Incidental match**:
A route target that appears in a candidate document but was not required by the query. It can be established only from candidate evidence.
_Avoid_: inferred coverage
