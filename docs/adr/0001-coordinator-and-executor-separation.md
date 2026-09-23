# Separate business role from executor

The review coordinator remains accountable for user intent, task routing, supervision, evidence acceptance, and delivery, while any assigned business role may be executed either by its specialist or by the coordinator. Contract v7 records executor mode independently from the task's business role and fixes the contract version on each attempt. This preserves delegation as the default while allowing a real, auditable takeover that uses the same domain method and acceptance contract; it avoids treating delegation as an independent blind review.
