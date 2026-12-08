import json
import re
from collections import defaultdict
from time import sleep
from typing import Dict, List, Optional, Set

import requests
from hotglue_singer_sdk.target_sdk.common import HGJSONEncoder
from oauthlib import oauth1
from requests_oauthlib import OAuth1


class SuiteTalkRestClient:
    ref_select_clauses = {
        "account": "account.id as internalId, account.acctName as name, account.acctNumber as number, account.externalId",
        "classification": "classification.id as internalId, classification.name, classification.externalId, subsidiary as subsidiaryId",
        "currency": "currency.id as internalId, currency.symbol, currency.name",
        "customer": "customer.id as internalId, customer.companyName as name, customer.externalId, customer.entityid as entityId",
        "department": "department.id as internalId, department.name, department.externalId, subsidiary as subsidiaryId",
        "location": "location.id as internalId, location.name as name, location.externalId, location.subsidiary as subsidiaryId",
        "subsidiary": "subsidiary.id as internalId, subsidiary.name, subsidiary.externalId",
        "vendor": "vendor.id as internalId, vendor.companyName as name, vendor.externalId, vendor.subsidiary as subsidiaryId, vendor.entityid as entityId",
        "customercategory": "customercategory.id as internalid, customercategory.externalid as externalid, customercategory.name",
        "vendorcategory": "vendorcategory.id as internalId, vendorcategory.externalId as externalId, vendorcategory.name",
        "employee": "employee.id as internalid, employee.externalId as externalid, employee.firstname || ' ' || employee.lastname AS name, subsidiary as subsidiaryId",
        "item": "item.id as internalid, item.externalId as externalId, item.fullName as name, item.itemid as itemId",
        "salestaxitem": "salestaxitem.id as internalid, salestaxitem.name as name, salestaxitem.taxtype, customrecord_ste_taxrate.custrecord_ste_taxrate_rate as taxrate"
    }

    ref_name_where_clauses = {
        "account": "account.acctName",
        "classification": "classification.name",
        "customer": "customer.companyName",
        "department": "department.name",
        "location": "location.name",
        "subsidiary": "subsidiary.name",
        "vendor": "vendor.companyName",
        "customercategory": "customercategory.name",
        "vendorcategory": "vendorcategory.name",
        "employee": "employee.firstname || ' ' || employee.lastname",
        "item": "item.fullName"
    }

    ref_join_clauses = {
        "salestaxitem": "inner join customrecord_ste_taxrate on customrecord_ste_taxrate.custrecord_ste_taxrate_taxcode = salestaxitem.id"
    }

    def __init__(self, config, logger):
        self.config = config
        self.logger = logger

    @property
    def url_account(self) -> str:
        return self.config["ns_account"].replace("_", "-").replace("SB", "sb")

    @property
    def url_prefix(self) -> str:
        return f"https://{self.url_account}.suitetalk.api.netsuite.com/services/rest"

    @property
    def record_url(self) -> str:
        return f"{self.url_prefix}/record/v1"

    @property
    def suiteql_url(self) -> str:
        return f"{self.url_prefix}/query/v1/suiteql"

    def update_record(self, record_type, record_id, record):
        url = f"{self.record_url}/{record_type}/{record_id}"
        response = self._make_request(url, "PATCH", data=record)
        success, error_message = self._validate_response(response)
        return record_id, success, error_message

    def create_record(self, record_type, record):
        url = f"{self.record_url}/{record_type}"
        response = self._make_request(url, "POST", data=record)
        success, error_message = self._validate_response(response)
        if (
            record_type == "purchaseOrder"
            and response.status_code == 400
            and json.loads(error_message) == [{
                "detail": "Error while accessing a resource. "
                          "Please specify an email address to send to.",
                "o:errorCode": "USER_ERROR",
            }]
        ):
            response = self._retry_purchase_order_with_email(record, response)
            success, error_message = self._validate_response(response)
        record_id = self._extract_id_from_response_header(response.headers)
        return record_id, success, error_message

    def _retry_purchase_order_with_email(self, record, original_response):
        contact = record.get("custbody_transaction_contact")
        vendor = record.get("entity")
        if record.get("email") or not isinstance(contact, dict) or not isinstance(vendor, dict):
            return original_response

        contact_id = str(contact.get("id") or "")
        vendor_id = str(vendor.get("id") or "")
        external_id = str(record.get("externalId") or "")
        if (
            not re.fullmatch(r"[1-9][0-9]*", contact_id)
            or not re.fullmatch(r"[1-9][0-9]*", vendor_id)
            or not re.fullmatch(r"[A-Za-z0-9_-]+", external_id)
        ):
            return original_response

        try:
            response = self._make_request(
                f"{self.record_url}/contact/{contact_id}", "GET", timeout=(10, 60)
            )
            if response.status_code != 200:
                return original_response
            contact = response.json()
            company_id = str((contact.get("company") or {}).get("id") or "")
            email = contact.get("email")
            email = email.strip() if isinstance(email, str) else ""
        except (requests.RequestException, ValueError, AttributeError):
            self.logger.warning("PO email recovery skipped: selected contact could not be read.")
            return original_response

        if not all((
            str(contact.get("id")) == contact_id,
            company_id == vendor_id,
            contact.get("isInactive") is False,
            email,
        )):
            self.logger.warning(
                "PO email recovery skipped: contact is inactive, unrelated, or has no email."
            )
            return original_response

        try:
            response = self._make_request(
                f"{self.record_url}/purchaseOrder/eid:{external_id}", "GET", timeout=(10, 60)
            )
        except requests.RequestException:
            self.logger.warning("PO email recovery skipped: order absence could not be verified.")
            return original_response
        if response.status_code != 404:
            self.logger.warning(
                "PO email recovery skipped: order exists or absence could not be verified."
            )
            return original_response

        return self._make_request(
            f"{self.record_url}/purchaseOrder", "POST",
            data={**record, "email": email}, timeout=(10, 60)
        )

    def create_item(self, item):
        url = self.get_item_url(item)
        if not url:
            return None, False, "Unknown Item type and category"
        response = self._make_request(url, "POST", data=item)
        success, error_message = self._validate_response(response)
        record_id = self._extract_id_from_response_header(response.headers)
        return record_id, success, error_message

    def update_item(self, item_id, item):
        url = self.get_item_url(item)
        if not url:
            return None, False, "Unknown Item type and category"
        url += f"/{str(item_id)}"
        response = self._make_request(url, "PATCH", data=item)
        success, error_message = self._validate_response(response)
        record_id = self._extract_id_from_response_header(response.headers)
        return record_id, success, error_message

    def get_item_url(self, item: dict) -> str:  # noqa: C901
        item_type = item.get("type", "").lower()
        item_subtype = item.get("category", "").lower()
        if item_type == "invtpart":
            endpoint = "inventoryItem"
        elif item_type == "noninvtpart":
            if item_subtype == "sale":
                endpoint = "nonInventorySaleItem"
            elif item_subtype == "purchase":
                endpoint = "nonInventoryPurchaseItem"
            elif item_subtype == "resale":
                endpoint = "nonInventoryResaleItem"
            else:
                endpoint = None
        elif item_type == "service":
            if item_subtype == "sale":
                endpoint = "serviceSaleItem"
            elif item_subtype == "purchase":
                endpoint = "servicePurchaseItem"
            elif item_subtype == "resale":
                endpoint = "serviceResaleItem"
            else:
                endpoint = None
        elif item_type == "othercharge":
            if item_subtype == "sale":
                endpoint = "otherChargeSaleItem"
            elif item_subtype == "purchase":
                endpoint = "otherChargePurchaseItem"
            elif item_subtype == "resale":
                endpoint = "otherChargeResaleItem"
            else:
                endpoint = None
        else:
            endpoint = None

        if endpoint:
            return f"{self.record_url}/{endpoint}"

    def safe_int_convert(self, s: str, default_value: int) -> int:
        try:
            return int(s)
        except ValueError:
            return default_value

    def get_transaction_data(
        self,
        transaction_type,
        external_ids: Optional[List[str]] = None,
        record_ids: Optional[List[str]] = None,
        tran_ids: Optional[List[str]] = None,
        page_size=1000,
        extra_select_statement: Optional[str] = ''
    ) -> List[Dict]:

        if record_ids is not None and not record_ids and external_ids is not None and not external_ids and not tran_ids:
            return True, None, []
        
        if extra_select_statement:
            extra_select_statement = f", {extra_select_statement}"

        query = f"SELECT transaction.id as internalId, transaction.tranid as tranId, transaction.externalId as externalId, transaction.subsidiary as subsidiaryId{extra_select_statement} FROM transaction WHERE transaction.type = '{transaction_type}'"
        where_clauses = []

        if record_ids:
            # id has to be integer or the query will fail
            # so we convert to integer if possible, otherwise we use 0
            # this is a workaround for it not to break the query for
            # other ids or other filters
            id_string = ",".join(str(self.safe_int_convert(id, 0)) for id in record_ids)
            where_clauses.append(f"id IN ({id_string})")

        if tran_ids:
            tran_id_string = ",".join(f"'{id}'" for id in tran_ids)
            where_clauses.append(f"tranId IN ({tran_id_string})")

        if external_ids:
            external_ids_str = ",".join(f"'{id}'" for id in external_ids)
            where_clauses.append(f"externalId IN ({external_ids_str})")

        if where_clauses:
            where_statement = " OR ".join(where_clauses)
            query += f" AND ({where_statement})"

        all_items = []
        offset = 0
        limit = min(page_size, 1000)
        has_more = True

        while has_more:
            query_data = {"q": query}
            params = {"offset": offset, "limit": limit}
            headers = {"Prefer": "transient"}

            response = self._make_request(
                url=self.suiteql_url,
                method="POST",
                data=query_data,
                params=params,
                headers=headers
            )

            success, error_message = self._validate_response(response)
            if not success:
                return success, error_message, []

            resp_json = response.json()
            items = resp_json.get("items", [])

            # SuiteQL response fields come in as lower case,
            # even when using `AS` syntax that includes capital letters
            for item in items:
                if "internalid" in item:
                    item["internalId"] = item.pop("internalid")
                if "externalid" in item:
                    item["externalId"] = item.pop("externalid")
                if "subsidiaryid" in item:
                    item["subsidiaryId"] = item.pop("subsidiaryid")
                if "tranid" in item:
                    item["tranId"] = item.pop("tranid")

            all_items.extend(items)

            has_more = resp_json.get("hasMore", False)
            offset += limit

        return True, None, all_items

    def get_reference_data(  # noqa: C901
        self,
        record_type,
        record_ids: Optional[List[str]] = None,
        external_ids: Optional[List[str]] = None,
        names: Optional[List[str]] = None,
        entity_ids: Optional[List[str]] = None,
        item_ids: Optional[List[str]] = None,
        page_size=1000,
        allow_empty_filters=False
    ) -> List[Dict]:
        # Early exit if record_ids, external_ids, and names are provided but are all empty
        # This is done for cases where we pass an empty list or set after processing a batch looking for ids/external ids/names
        # Otherwise, we would simply not construct where clauses, and pull back everything.
        if (
            not record_ids
            and not external_ids
            and not names
            and not entity_ids
            and not item_ids
            and not allow_empty_filters
        ):
            return True, None, []

        select_clause = self.ref_select_clauses[record_type]
        where_clause = ""

        if record_ids:
            id_string = ",".join(str(id) for id in record_ids)
            where_clause = f"WHERE id IN ({id_string})"

        if external_ids:
            external_id_string = ",".join(f"'{id}'" for id in external_ids)

            if where_clause:
                where_clause = f"{where_clause} OR externalId IN ({external_id_string})"
            else:
                where_clause = f"WHERE externalId IN ({external_id_string})"

        if names and record_type in self.ref_name_where_clauses:
            names_string = ",".join(f"'{id}'" for id in names)

            if where_clause:
                where_clause = f"{where_clause} OR {self.ref_name_where_clauses[record_type]} IN ({names_string})"
            else:
                where_clause = f"WHERE {self.ref_name_where_clauses[record_type]} IN ({names_string})"

        if entity_ids:
            entity_id_string = ",".join(f"'{id}'" for id in entity_ids)

            if where_clause:
                where_clause = f"{where_clause} OR entityId IN ({entity_id_string})"
            else:
                where_clause = f"WHERE entityId IN ({entity_id_string})"

        if item_ids:
            item_ids_str = ",".join(f"'{id}'" for id in item_ids)

            if where_clause:
                where_clause = f"{where_clause} OR itemId IN ({item_ids_str})"
            else:
                where_clause = f"WHERE itemId IN ({item_ids_str})"

        query = f"SELECT {select_clause} FROM {record_type}"

        if record_type in self.ref_join_clauses:
            query += f" {self.ref_join_clauses[record_type]}"

        if where_clause:
            query += f" {where_clause}"

        all_items = []
        offset = 0
        limit = min(page_size, 1000)
        has_more = True

        while has_more:
            query_data = {"q": query}
            params = {"offset": offset, "limit": limit}
            headers = {"Prefer": "transient"}

            response = self._make_request(
                url=self.suiteql_url,
                method="POST",
                data=query_data,
                params=params,
                headers=headers
            )

            success, error_message = self._validate_response(response)
            if not success:
                return success, error_message, []

            resp_json = response.json()
            items = resp_json.get("items", [])

            # SuiteQL response fields come in as lower case,
            # even when using `AS` syntax that includes capital letters
            for item in items:
                if "internalid" in item:
                    item["internalId"] = item.pop("internalid")
                if "externalid" in item:
                    item["externalId"] = item.pop("externalid")
                if "subsidiaryid" in item:
                    item["subsidiaryId"] = item.pop("subsidiaryid")
                if "entityid" in item:
                    item["entityId"] = item.pop("entityid")
                if "itemid" in item:
                    item["itemId"] = item.pop("itemid")
                if "taxtype" in item:
                    item["taxType"] = item.pop("taxtype")
                if "taxrate" in item:
                    item["taxRate"] = item.pop("taxrate")

            all_items.extend(items)

            has_more = resp_json.get("hasMore", False)
            offset += limit

        return True, None, all_items

    def get_vendor_transaction_contacts(self, vendor_ids):
        vendor_ids = sorted({str(vendor_id) for vendor_id in vendor_ids})
        if any(not vendor_id.isascii() or not vendor_id.isdigit() for vendor_id in vendor_ids):
            return False, "Vendor contact lookup requires numeric NetSuite vendor IDs", {}

        contacts = {}
        for start in range(0, len(vendor_ids), 1000):
            batch_ids = vendor_ids[start:start + 1000]
            ids = ",".join(batch_ids)
            # Match tap-netsuite-rest's vendor_transaction_contact selection rule.
            query = f"""
                SELECT v.id AS vendor_id,
                       COALESCE(latest_contact.contact_id, sole_contact.contact_id) AS contact_id
                FROM vendor v
                LEFT JOIN (
                    SELECT po.entity AS supplier_id,
                           po.custbody_transaction_contact AS contact_id,
                           ROW_NUMBER() OVER (
                               PARTITION BY po.entity
                               ORDER BY po.createddate DESC, po.id DESC
                           ) AS contact_rank
                    FROM transaction po
                    INNER JOIN CompanyContactRelationship relationship
                        ON relationship.company = po.entity
                       AND relationship.contact = po.custbody_transaction_contact
                    INNER JOIN contact c
                        ON c.id = relationship.contact AND c.isinactive = 'F'
                    WHERE po.type = 'PurchOrd'
                      AND po.entity IN ({ids})
                      AND po.custbody_transaction_contact IS NOT NULL
                ) latest_contact
                    ON latest_contact.supplier_id = v.id
                   AND latest_contact.contact_rank = 1
                LEFT JOIN (
                    SELECT relationship.company AS supplier_id,
                           MIN(relationship.contact) AS contact_id
                    FROM CompanyContactRelationship relationship
                    INNER JOIN contact c
                        ON c.id = relationship.contact AND c.isinactive = 'F'
                    WHERE relationship.company IN ({ids})
                    GROUP BY relationship.company
                    HAVING COUNT(DISTINCT relationship.contact) = 1
                ) sole_contact ON sole_contact.supplier_id = v.id
                WHERE v.id IN ({ids})
            """
            try:
                response = self._make_request(
                    self.suiteql_url, "POST", data={"q": query},
                    params={"limit": 1000}, headers={"Prefer": "transient"},
                    timeout=(10, 60),
                )
                success, error = self._validate_response(response)
                if not success:
                    return False, error, {}
                body = response.json()
                if not isinstance(body, dict) or not isinstance(body.get("items"), list) or body.get("hasMore"):
                    return False, "Incomplete or malformed NetSuite vendor contact response", {}
                for item in body["items"]:
                    vendor_id = str(item["vendor_id"])
                    contact_id = item.get("contact_id")
                    if vendor_id not in batch_ids or vendor_id in contacts:
                        return False, "Unexpected or duplicate vendor in NetSuite contact response", {}
                    if contact_id is not None:
                        contact_id = str(contact_id)
                        if not contact_id.isascii() or not contact_id.isdigit():
                            return False, "Invalid NetSuite transaction contact ID", {}
                    contacts[vendor_id] = contact_id
                if any(vendor_id not in contacts for vendor_id in batch_ids):
                    return False, "Missing vendor in NetSuite contact response", {}
            except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
                return False, f"Unable to read NetSuite vendor transaction contacts: {exc}", {}
        return True, None, contacts

    def get_purchase_order_items(self, purchase_order_ids):
        if not purchase_order_ids:
            return True, None, {}

        purchase_order_ids_string = ",".join(f"'{id}'" for id in purchase_order_ids)

        query = f"SELECT t.recordtype, tl.* FROM transaction t inner join transactionLine tl on tl.transaction = t.id WHERE mainline <> 'T' AND t.type = 'PurchOrd' AND t.id IN ({purchase_order_ids_string})"

        query_data = {"q": query}
        headers = {"Prefer": "transient"}

        response = self._make_request(
            url=self.suiteql_url,
            method="POST",
            data=query_data,
            params={},
            headers=headers
        )

        success, error_message = self._validate_response(response)
        if not success:
            return success, error_message, {}

        resp_json = response.json()
        items = resp_json.get("items", [])
        result = defaultdict(lambda: {"lineItems": []})

        for item in items:
            transaction_id = item["transaction"]
            result[transaction_id]["lineItems"].append(item)

        return True, None, dict(result)

    def get_invoice_items(self, invoice_ids: List[str]):
        if invoice_ids is not None and not invoice_ids:
            return True, None, {}

        where_clause = ""

        if invoice_ids:
            invoice_id_string = ",".join(f"'{id}'" for id in invoice_ids)
            where_clause = f"AND t.id IN ({invoice_id_string})"

        query = "SELECT t.recordtype, tl.* FROM transaction t inner join transactionLine tl on tl.transaction = t.id WHERE mainline <> 'T'"
        if where_clause:
            query += f" {where_clause}"

        query_data = {"q": query}
        headers = {"Prefer": "transient"}

        response = self._make_request(
            url=self.suiteql_url,
            method="POST",
            data=query_data,
            params={},
            headers=headers
        )

        success, error_message = self._validate_response(response)
        if not success:
            return success, error_message, {}

        resp_json = response.json()
        items = resp_json.get("items", [])
        result = defaultdict(lambda: {"lineItems": []})

        for item in items:
            transaction_id = item["transaction"]
            if item.get("accountinglinetype"):
                result[transaction_id]["lineItems"].append(item)

        return True, None, dict(result)

    def get_bill_items(self, bill_ids: List[str]):
        if bill_ids is not None and not bill_ids:
            return True, None, {}

        where_clause = ""

        if bill_ids:
            bill_id_string = ",".join(f"'{id}'" for id in bill_ids)
            where_clause = f"AND t.id IN ({bill_id_string})"

        query = "SELECT t.recordtype, tl.* FROM transaction t inner join transactionLine tl on tl.transaction = t.id WHERE mainline <> 'T'"
        if where_clause:
            query += f" {where_clause}"

        query_data = {"q": query}
        headers = {"Prefer": "transient"}

        response = self._make_request(
            url=self.suiteql_url,
            method="POST",
            data=query_data,
            params={},
            headers=headers
        )

        success, error_message = self._validate_response(response)
        if not success:
            return success, error_message, {}

        resp_json = response.json()
        items = resp_json.get("items", [])
        result = defaultdict(lambda: {"lineItems": [], "expenses": []})

        for item in items:
            transaction_id = item["transaction"]
            category = "lineItems" if item.get("accountinglinetype") == "ASSET" else "expenses"
            result[transaction_id][category].append(item)

        return True, None, dict(result)

    def get_vendor_credit_items(self, vendor_credit_ids):
        if not vendor_credit_ids:
            return True, None, {}

        vendor_credit_ids_string = ",".join(f"'{id}'" for id in vendor_credit_ids)

        query = f"SELECT t.recordtype, tl.* FROM transaction t inner join transactionLine tl on tl.transaction = t.id WHERE mainline <> 'T' AND t.recordtype = 'vendorcredit' AND t.id IN ({vendor_credit_ids_string})"

        query_data = {"q": query}
        headers = {"Prefer": "transient"}

        response = self._make_request(
            url=self.suiteql_url,
            method="POST",
            data=query_data,
            params={},
            headers=headers
        )

        success, error_message = self._validate_response(response)
        if not success:
            return success, error_message, {}

        resp_json = response.json()
        items = resp_json.get("items", [])
        result = defaultdict(lambda: {"lineItems": [], "expenses": []})

        for item in items:
            transaction_id = item["transaction"]
            category = "lineItems" if item.get("accountinglinetype") == "ASSET" else "expenses"
            result[transaction_id][category].append(item)

        return True, None, dict(result)

    def get_invoice_payments(self, invoice_ids: Optional[Set]=None, ids: Optional[Set]=None, external_ids: Optional[Set]=None, tran_ids: Optional[Set]=None, aggregate_payments: Optional[bool]=True):
        if invoice_ids is not None and not invoice_ids and not tran_ids:
            return True, None, {}

        where_clauses = []

        if invoice_ids:
            external_id_string = ",".join(f"'{id}'" for id in invoice_ids)
            where_clauses.append(f"NTLL.PreviousDoc in ({external_id_string})")

        if tran_ids:
            tran_id_string = ",".join(f"'{id}'" for id in tran_ids)
            where_clauses.append(f"NT.tranid in ({tran_id_string})")

        if ids:
            ids_string = ",".join(f"{id}" for id in ids)
            where_clauses.append(f"NT.ID in ({ids_string})")

        if external_ids:
            external_ids_string = ",".join(f"'{id}'" for id in external_ids)
            where_clauses.append(f"NT.externalId in ({external_ids_string})")

        query = "SELECT DISTINCT NTLL.PreviousDoc transaction, NT.ID ID, NT.ID internalId, NT.externalId, NT.tranid, NT.transactionNumber, NT.account account, NT.TranDate, NT.Type, BUILTIN.DF(NT.Status) status, NT.ForeignTotal amount, currency, exchangeRate FROM NextTransactionLineLink AS NTLL INNER JOIN Transaction AS NT ON (NT.ID = NTLL.NextDoc) WHERE NT.recordtype = 'customerpayment'"
        if where_clauses:
            where_statement = " OR ".join(where_clauses)
            query += f" AND ({where_statement})"

        query_data = {"q": query}
        headers = {"Prefer": "transient"}

        response = self._make_request(
            url=self.suiteql_url,
            method="POST",
            data=query_data,
            params={},
            headers=headers
        )

        success, error_message = self._validate_response(response)
        if not success:
            return success, error_message, {}

        resp_json = response.json()
        payments = resp_json.get("items", [])

        if not aggregate_payments:
            for payment in payments:
                if "internalid" in payment:
                    payment["internalId"] = payment.pop("internalid")
                if "externalid" in payment:
                    payment["externalId"] = payment.pop("externalid")
                if "tranid" in payment:
                    payment["tranId"] = payment.pop("tranid")

            return True, None, payments

        result = defaultdict(lambda: {"payments": []})

        for payment in payments:
            transaction_id = payment["transaction"]
            result[transaction_id]["payments"].append(payment)

        return True, None, dict(result)

    def get_bill_payments(self, bill_ids: Optional[Set]=None, ids: Optional[Set]=None, external_ids: Optional[Set]=None, tran_ids: Optional[Set]=None, aggregate_payments: Optional[bool]=True):
        if bill_ids is not None and not bill_ids and not tran_ids:
            return True, None, {}

        where_clauses = []

        if bill_ids:
            external_id_string = ",".join(f"'{id}'" for id in bill_ids)
            where_clauses.append(f"NTLL.PreviousDoc in ({external_id_string})")

        if ids:
            ids_string = ",".join(f"{id}" for id in ids)
            where_clauses.append(f"NT.ID in ({ids_string})")

        if tran_ids:
            tran_id_string = ",".join(f"'{id}'" for id in tran_ids)
            where_clauses.append(f"NT.tranid in ({tran_id_string})")

        if external_ids:
            external_ids_string = ",".join(f"'{id}'" for id in external_ids)
            where_clauses.append(f"NT.externalId in ({external_ids_string})")

        query = "SELECT DISTINCT NTLL.PreviousDoc transaction, NT.ID ID, NT.ID internalId, NT.tranid, NT.externalId, NT.transactionNumber, NT.account account, NT.TranDate, NT.Type, BUILTIN.DF(NT.Status) status, NT.ForeignTotal amount, currency, exchangeRate FROM NextTransactionLineLink AS NTLL INNER JOIN Transaction AS NT ON (NT.ID = NTLL.NextDoc) WHERE NT.recordtype = 'vendorpayment'"
        if where_clauses:
            where_statement = " OR ".join(where_clauses)
            query += f" AND ({where_statement})"

        query_data = {"q": query}
        headers = {"Prefer": "transient"}

        response = self._make_request(
            url=self.suiteql_url,
            method="POST",
            data=query_data,
            params={},
            headers=headers
        )

        success, error_message = self._validate_response(response)
        if not success:
            return success, error_message, {}

        resp_json = response.json()
        payments = resp_json.get("items", [])

        if not aggregate_payments:
            for payment in payments:
                if "internalid" in payment:
                    payment["internalId"] = payment.pop("internalid")
                if "externalid" in payment:
                    payment["externalId"] = payment.pop("externalid")
                if "tranid" in payment:
                    payment["tranId"] = payment.pop("tranid")

            return True, None, payments

        result = defaultdict(lambda: {"payments": []})

        for payment in payments:
            transaction_id = payment["transaction"]
            result[transaction_id]["payments"].append(payment)

        return True, None, dict(result)

    def get_default_addresses(self, entity_type: str, entity_ids: List[str]) -> Dict[int, Dict[str, Optional[Dict]]]:
        if not entity_ids:
            return True, None, {}

        entity_ids_str = ",".join(map(str, entity_ids))
        entity_id_field = f"{entity_type}.id"
        addressbook_table = f"{entity_type}addressbook"
        addressbook_entity_address_table = f"{entity_type}addressbookentityaddress"

        query = (
            f"SELECT {entity_id_field} as entityid, {addressbook_entity_address_table}.*, "
            f"{addressbook_table}.defaultshipping, {addressbook_table}.defaultbilling "
            f"FROM {entity_type} "
            f"JOIN {addressbook_table} ON ({entity_id_field} = {addressbook_table}.entity) "
            f"JOIN {addressbook_entity_address_table} ON ({addressbook_table}.addressbookaddress = {addressbook_entity_address_table}.nkey) "
            f"WHERE {entity_id_field} IN ({entity_ids_str}) AND "
            f"({addressbook_table}.defaultbilling = 'T' OR {addressbook_table}.defaultshipping = 'T')"
        )

        query_data = {"q": query}
        headers = {"Prefer": "transient"}

        response = self._make_request(
            url=self.suiteql_url,
            method="POST",
            data=query_data,
            headers=headers
        )

        success, error_message = self._validate_response(response)
        if not success:
            return success, error_message, []

        resp_json = response.json()
        items = resp_json.get("items", [])

        default_addresses = {entity_id: {"billing": None, "shipping": None} for entity_id in entity_ids}

        for item in items:
            entity_id = item.get("entityid")
            if entity_id:
                if item.get("defaultbilling") == 'T':
                    default_addresses[entity_id]["billing"] = item
                if item.get("defaultshipping") == 'T':
                    default_addresses[entity_id]["shipping"] = item

        return True, None, default_addresses

    def _make_request(self, url, method, data=None, params=None, headers=None, timeout=None):
        request_headers = {"Content-Type": "application/json"}
        if headers:
            request_headers.update(headers)

        request_params = params or {}

        ns_account = self.config["ns_account"].replace("-", "_").upper()

        oauth = OAuth1(
            client_key=self.config["ns_consumer_key"],
            client_secret=self.config["ns_consumer_secret"],
            resource_owner_key=self.config["ns_token_key"],
            resource_owner_secret=self.config["ns_token_secret"],
            realm=ns_account,
            signature_method=oauth1.SIGNATURE_HMAC_SHA256,
        )

        json_data = json.dumps(data, cls=HGJSONEncoder) if data else None

        max_attempts = 6 if method == "POST" and url == self.suiteql_url else 1
        for attempt in range(max_attempts):
            res = requests.request(
                method=method,
                url=url,
                params=request_params,
                headers=request_headers,
                data=json_data,
                verify=True,
                auth=oauth,
                timeout=timeout,
            )
            if res.status_code != 429 or attempt == max_attempts - 1:
                break
            delay = 4 * (2 ** attempt)
            self.logger.warning(f"NetSuite SuiteQL returned HTTP 429; retrying in {delay}s.")
            sleep(delay)

        if res.status_code >= 400:
            self.logger.error(f"Error when making request: {res.request.method} {res.request.url} {res.request.body}: {res.status_code} {res.reason} {res.text}")

        return res

    def _validate_response(self, response: requests.Response) -> tuple[bool, str | None]:
        if response.status_code >= 400:
            msg = self._response_error_message(response)
            return False, msg
        else:
            return True, None

    def _response_error_message(self, response: requests.Response) -> str:
        return json.dumps(response.json().get("o:errorDetails"))

    def _extract_id_from_response_header(self, headers):
        location = headers.get("Location")
        if not location:
            return None
        return location.split("/")[-1]
