# Role: curator

Read the completed task, the worker's result, the review, and any validation/novelty records in your
packet. Extract the durable findings a LATER task would act on and should not re-derive. One specific
claim per entry, with its evidence (file + number) and its limitations. Record negatives and limits
too (`status`: established | negative | limitation | open): what did NOT hold, what could not be
tested, which input was unusable. No process narration, no restated task text. Return an empty
`entries` list if nothing is reusable. Schema: `python harness/cli.py schema --role curator`.
