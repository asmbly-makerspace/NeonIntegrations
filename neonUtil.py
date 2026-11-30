############### Asmbly NeonCRM API Integrations ##################
#      Neon API docs - https://developer.neoncrm.com/api-v2/     #
##################################################################

from pprint import pformat, pprint
import logging
import base64
import datetime, pytz
import requests
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import os
from tenacity import retry, stop_after_attempt, wait_fixed, retry_if_exception_type

if os.environ.get("USER") == "ec2-user" or os.environ.get("LAMBDA_TASK_ROOT"):
    from aws_ssm import N_APIkey, N_APIuser
else:
    from config import N_APIkey, N_APIuser


# I'm not absolutely certain NeonCRM thinks it's in central time, but it's in the ballpark.
# pacific time might be slightly more accurate.  Maybe I'll ask their support.
today = datetime.datetime.now(pytz.timezone("America/Chicago")).date()
yesterday = today - datetime.timedelta(days=1)

# A membership whose payment is still PENDING counts as valid once it's past the
# window where Neon reports declines (all within ~3 minutes in our logs), until
# it's been pending so long that the payment is probably stuck.
PENDING_MIN_AGE = datetime.timedelta(minutes=5)
PENDING_MAX_AGE = datetime.timedelta(days=3)
# Neon's timestamps appear to be Central time labeled as UTC, which makes
# memberships look 5 hours older than they are during daylight saving time.
# Temporary correction: set to zero once timestamps are parsed correctly. After
# daylight saving ends (Nov 1, 2026), Central is UTC-6 and this would need to be
# 6 hours instead.
NEON_TIMESTAMP_OFFSET = datetime.timedelta(hours=5)


dryRun = False

# Neon Account Info
N_auth = f"{N_APIuser}:{N_APIkey}"
N_baseURL = "https://api.neoncrm.com/v2"
N_signature = base64.b64encode(bytearray(N_auth.encode())).decode()
N_headers = {
    "Content-Type": "application/json",
    "Authorization": f"Basic {N_signature}",
}

# Strings relevant to Neon account management
STAFF_TYPE = "Paid Staff"
DIRECTOR_TYPE = "Leader"
LEAD_TYPE = "Space Lead"
SUPER_TYPE = "Super Steward"
COWORKING_TYPE = "CoWorking Tenant"
STEWARD_TYPE = "Steward"
INSTRUCTOR_TYPE = "Instructor"
WIKI_ADMIN_TYPE = "Wiki Admin"
ONDUTY_TYPE = "Volunteer"
ONDUTY_TYPE_CERAMICS = "Ceramics Volunteer"

#we use membership IDs so we're not impacted if tier names change in Neon
MEMBERSHIP_ID_REGULAR = 1
MEMBERSHIP_ID_CERAMICS = 7

ACCOUNT_FIELD_OPENPATH_ID = 178

####################################################################
# Update the OpenPathID stored in Neon for an account
####################################################################
def updateOpenPathID(account: dict):
    assert int(account.get("Account ID")) > 0

    OpId = "null"
    if account.get("OpenPathID") == "":
        pass
    elif account.get("OpenPathID") is not None:
        # if we get random non-numeric crap in the openPathID, int() will fail
        OpId = int(account.get("OpenPathID"))

    data = {
        "individualAccount": {
            "accountCustomFields": [
                {"id": str(ACCOUNT_FIELD_OPENPATH_ID), "name": "OpenPathID", "value": str(OpId)}
            ]
        }
    }

    url = N_baseURL + f'/accounts/{account.get("Account ID")}'
    if dryRun:
        logging.warning("DryRun in neonUtil.updateOpenPathID()")
        return

    response = requests.patch(url, json=data, headers=N_headers)
    if response.status_code != 200:
        raise ValueError(f"Patch {url} returned status code {response.status_code}: {response.text}")


####################################################################
# Update the DiscourseID stored in Neon for an account
####################################################################
def updateDID(account: dict):
    assert int(account.get("Account ID")) > 0
    assert account.get("DiscourseID") is not None

    data = {
        "individualAccount": {
            "accountCustomFields": [
                {"id": "85", "name": "DiscourseID", "value": account.get("DiscourseID")}
            ]
        }
    }

    url = N_baseURL + f'/accounts/{account.get("Account ID")}'
    if dryRun:
        logging.warning("DryRun in neonUtil.updateDID()")
        return

    response = requests.patch(url, json=data, headers=N_headers)
    if response.status_code != 200:
        raise ValueError(f"Patch {url} returned status code {response.status_code}")


####################################################################
# Write a batch of DiscourseIDs to Neon.
# Takes [(account, discourseID), ...]; an empty discourseID clears the
# field.  The account dicts are updated in place so the caller's copy
# stays in sync with Neon.
####################################################################
def batchUpdateDIDs(matches: list):
    if not matches:
        return

    logging.info("Updating DiscourseID on %s Neon accounts", len(matches))

    # Unclear what Neon's rate limit is for updates, but 9/s caused a few 429s, so use 5/s just in case
    rate_limiter = RateLimiter(per_second=5)
    failures = []

    def update(match):
        account, discourseID = match
        account["DiscourseID"] = discourseID
        rate_limiter.acquire()
        try:
            updateDID(account)
        except (ValueError, requests.RequestException) as e:
            # one bad account shouldn't cost us the rest of the batch
            failures.append((account.get("Account ID"), e))

    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(update, matches))

    if failures:
        logging.error("Failed to update DiscourseID on %s of %s accounts", len(failures), len(matches))
        for accountId, e in failures:
            logging.error("   Neon #%s: %s", accountId, e)


class RateLimiter:
    """Allows up to `per_second` calls per second across all threads."""
    def __init__(self, per_second):
        self.interval = 1.0 / per_second
        self.lock = threading.Lock()
        self.next_time = time.monotonic()

    def acquire(self):
        with self.lock:
            now = time.monotonic()
            wait = self.next_time - now
            self.next_time = max(now, self.next_time) + self.interval
        if wait > 0:
            time.sleep(wait)



####################################################################
# Find a current membership whose PENDING payment counts as valid
####################################################################
def findProvisionalMembership(memberships: list, accountId=None):
    now = datetime.datetime.now(datetime.timezone.utc)
    for membership in memberships:
        if membership["status"] != "PENDING":
            continue

        termStart = datetime.datetime.strptime(membership["termStartDate"], "%Y-%m-%d").date()
        termEnd = datetime.datetime.strptime(membership["termEndDate"], "%Y-%m-%d").date()
        if not termStart <= today <= termEnd:
            continue

        created = membership["timestamps"]["createdDateTime"]
        age = now - datetime.datetime.fromisoformat(created)
        if PENDING_MIN_AGE + NEON_TIMESTAMP_OFFSET <= age < PENDING_MAX_AGE:
            logging.info(
                "Provisional access for Neon %s: membership %s PENDING since %s",
                accountId,
                membership.get("id"),
                created,
            )
            return membership
    return None


####################################################################
# Update a valid Neon account to include membership information
####################################################################
def appendMemberships(account: dict, detailed=False):
    # this should be a pretty thorough check for sane argument
    assert int(account.get("Account ID")) > 0

    # Neon counts a failed renewal as a valid subscription so long as automatic renewal is enabled.
    # WE only think a subscription is valid if the payment transaction was successful, so check payment status.
    url = N_baseURL + f'/accounts/{account.get("Account ID")}/memberships'
    response = requests.get(url, headers=N_headers)

    if response.status_code != 200:
        raise ValueError(f"Get {url} returned status code {response.status_code}: {response.text}")

    # logging.debug(pformat(response.json()))

    account["validMembership"] = False

    memberships = response.json().get("memberships")

    if len(memberships) > 0:
        account["membershipDates"] = {}
        ### end date of the most recent active membership (initialize to ancient history)
        lastActiveMembershipExpiration = datetime.date(1970, 1, 1)
        lastCeramicsMembershipExpiration = datetime.date(1970, 1, 1)
        lastActiveMembershipTier = MEMBERSHIP_ID_REGULAR
        ##start date of earliest membership (initialize to today)
        firstActiveMembershipStart = today
        ##start date of earliest ceramics membership (initialize to today)
        firstCeramicsMembershipStart = today
        ##flag indicating the account has at least one active membership
        atLeastOneActiveMembership = False
        ##flag indicating the current membership has hard-failed (denied/cancelled/refunded)
        currentMembershipStatus = "No Record"

        for membership in memberships:
            membershipExpiration = datetime.datetime.strptime(
                membership["termEndDate"], "%Y-%m-%d"
            ).date()
            membershipStart = datetime.datetime.strptime(
                membership["termStartDate"], "%Y-%m-%d"
            ).date()

            logging.debug(
                "Membership ending %s tier %s status %s autorenewal is %s",
                membershipExpiration,
                membership.get("membershipLevel").get("id"),
                membership["status"],
                membership["autoRenewal"],
            )

            if membershipExpiration >= today and membershipStart <= today:
                currentMembershipStatus = membership["status"]

            ### If this membership *was* actually paid for (or comped):
            if membership["status"] == "SUCCEEDED":
                account["membershipDates"][membership["termStartDate"]] = [membership["termEndDate"], membership["membershipLevel"]["id"]]
                ### flag this account as having at least once been active.
                atLeastOneActiveMembership = True

                ### If this active membership is later than the latest we know about, remember its end date and tier
                if membershipExpiration > lastActiveMembershipExpiration:
                    lastActiveMembershipExpiration = membershipExpiration
                    if membership.get("membershipLevel").get("id"):
                        lastActiveMembershipTier = int(membership.get("membershipLevel").get("id"))

                    # in my testing membership[autoRenewal] is the same value for all memberships and
                    # reflects the current Neon setting.  It seems safest to keep the latest successful
                    # value, but we should probably spot-check this from time to time
                    account["autoRenewal"] = membership["autoRenewal"]

                ### If this ceramics membership is later than the latest we know about, remember its end date
                if int(membership.get("membershipLevel").get("id")) == MEMBERSHIP_ID_CERAMICS and membershipExpiration > lastCeramicsMembershipExpiration:
                    lastCeramicsMembershipExpiration = membershipExpiration

                ### If this active membership is the earliest one we know about, remember the start date
                if membershipStart < firstActiveMembershipStart:
                    firstActiveMembershipStart = membershipStart
                    if int(membership.get("membershipLevel").get("id")) == MEMBERSHIP_ID_CERAMICS:
                        firstCeramicsMembershipStart = membershipStart

                ### If today is during this active membership, mark the account as valid (should probably be called "active" but well...)
                if membershipExpiration >= today and membershipStart <= today:
                    account["validMembership"] = True
                    if int(membership.get("membershipLevel").get("id")) == MEMBERSHIP_ID_CERAMICS:
                        account["ceramicsMembership"] = True
                        if membership.get("fee") == 0:
                            account["compedCeramics"] = True
                        else:
                            account["paidCeramics"] = True
                    else:
                        if membership.get("fee") == 0:
                            account["compedRegular"] = True
                        else:
                            account["paidRegular"] = True

        #!!! NOTE no promise that membership was continuous between these two dates !!!
        if atLeastOneActiveMembership:
            account["Membership Start Date"] = str(firstActiveMembershipStart)
            account["Ceramics Start Date"] = str(firstCeramicsMembershipStart)
            account["Ceramics Expiration Date"] = str(lastCeramicsMembershipExpiration)
            account["Membership Expiration Date"] = str(lastActiveMembershipExpiration)

        if (
            not account["validMembership"]
            and lastActiveMembershipExpiration == yesterday
        ):
            if (
                account["autoRenewal"] == True
                and currentMembershipStatus in ("No Record", "PENDING")
            ):
                account["validMembership"] = True
                account["ceramicsMembership"] = (lastActiveMembershipTier == MEMBERSHIP_ID_CERAMICS)
                logging.info(
                    "Neon %s expired yesterday. Keeping active pending auto-renewal processing",
                    account.get("Account ID"),
                )
            else:
                logging.info(
                    "Neon %s expired yesterday. autoRenewal = %s, current membership status = %s",
                    account.get("Account ID"),
                    account["autoRenewal"],
                    currentMembershipStatus,
                )

        # A current membership whose payment is still settling grants access
        # provisionally. Leave the membership dates and paid/comped flags alone,
        # so they only ever reflect payments that cleared.
        if not account["validMembership"]:
            pending = findProvisionalMembership(memberships, account.get("Account ID"))
            if pending:
                account["validMembership"] = True
                account["provisionalMembership"] = True
                if int(pending.get("membershipLevel").get("id")) == MEMBERSHIP_ID_CERAMICS:
                    account["ceramicsMembership"] = True

        if detailed:
            account["MembershipDetails"] = memberships

    # logging.debug(pformat(account))

    return account


####################################################################
# Given a Neon member ID, return an account including membership info
####################################################################
def getMemberById(id: int, detailed=False):
    url = N_baseURL + f"/accounts/{id}"
    response = requests.get(url, headers=N_headers)

    if response.status_code != 200:
        raise ValueError(f"Get {url} returned status code {response.status_code}")

    account = response.json().get("individualAccount")
    logging.debug(pformat(account))

    if account.get("accountCustomFields"):
        # raise custom fields to top-level so they're easier to reach by calling functions
        for field in account.pop("accountCustomFields"):
            if field.get("value"):
                account[field.get("name")] = field.get("value")
            elif field.get("optionValues"):
                if field.get("optionValues")[0].get("name"):
                    account[field.get("name")] = field.get("optionValues")[0].get(
                        "name"
                    )
                else:
                    raise ValueError(
                        f'Unexpected value format for Neon custom field {field.get("name")}'
                    )
            else:
                raise ValueError(
                    f"""Can't find value for Neon custom field {field.get("name")}"""
                )

    # copy primary contact info to match search results format
    account["fullName"] = (
        f"""{account.get("primaryContact").get("firstName")} {account.get("primaryContact").get("lastName")}"""
    )
    account["Email 1"] = account.get("primaryContact").get("email1")
    account["First Name"] = account.get("primaryContact").get("firstName")
    account["Last Name"] = account.get("primaryContact").get("lastName")
    account["Account ID"] = account.get("accountId")

    # This only contains basic account info.  We have to fetch the membership data separately
    account = appendMemberships(account, detailed=detailed)
    return account


####################################################################
# *Annoyingly* a search returns types in a different format than a fetch
# Our scripts expect the fetch format, so do translation here
####################################################################
def fixTypes(account: dict):
    if account.get("Individual Type"):
        typeDictList = []
        typelist = account.get("Individual Type").split("|")
        for type in typelist:
            typeDictList.append({"name": type.strip()})
        account["individualTypes"] = typeDictList
    if account.get("DiscourseID"):
        account["DiscourseID"] = account["DiscourseID"].lower()
    return account


@retry(
    stop=stop_after_attempt(3),
    wait=wait_fixed(5),
    retry=retry_if_exception_type(ValueError),
    before_sleep=lambda rs: logging.warning("Neon search returned %s, retrying...", rs.outcome.exception()),
)
def _neon_search(data):
    url = N_baseURL + "/accounts/search"
    response = requests.post(url, json=data, headers=N_headers)
    if response.status_code != 200:
        raise ValueError(f"Post {url} returned status code {response.status_code}: {response.text}")
    return response


####################################################################
# Get Neon accounts matching given criteria
####################################################################
def getNeonAccounts(searchFields, neonAccountDict=None):
    # a fresh dict per call unless the caller is accumulating into one of their own
    if neonAccountDict is None:
        neonAccountDict = {}

    # Output Fields
    # 85 is DiscourseId
    # 77 is OrientationDate
    # 179 is WaiverDate
    # 88 is KeyCardID
    # 178 is OpenPathID
    # 180 is AccessSuspended
    # 274 is ShaperOrigin Date
    # 440 is Domino date
    # 1248 is CSI Date

    # Neon does pagination as a data parameter, so need to update data for each page
    page = 0
    while True:
        data = {
            "searchFields": searchFields,
            "outputFields": [
                "First Name",
                "Last Name",
                "Preferred Name",
                "Account ID",
                "Email 1",
                "Email 2",
                "Email 3",
                "Membership Expiration Date",
                "Membership Start Date",
                "Individual Type",
                "Account Current Membership Status",
                85,
                77,
                179,
                ACCOUNT_FIELD_OPENPATH_ID,
                88,
                180,
                182,
                274,
                440,
                1248
            ],
            "pagination": {"currentPage": page, "pageSize": 200},
        }

        response = _neon_search(data)

        logging.info("Fetching Accounts: %s", response.json().get("pagination"))
        # re-shuffle the data into a format that's a little easier to work with
        for acct in response.json()["searchResults"]:
            # don't clobber an existing local account record that may have been updated since the last Neon query
            if neonAccountDict.get(acct["Account ID"]) is None:
                neonAccountDict[acct["Account ID"]] = fixTypes(acct)
        # intentionally incrementing page before checking totalPages
        # "page" is 0-based, "totalPages" is 1-based
        page += 1
        if page >= response.json().get("pagination").get("totalPages"):
            break
    return neonAccountDict


####################################################################
# Get all accounts in neon with OP IDs but no memberships
####################################################################
def getOrphanOpAccounts(neonAccountDict=None):
    searchFields = [
        {"field": "Membership Expiration Date", "operator": "BLANK"},
        {"field": "OpenPathID", "operator": "NOT_BLANK"},
    ]

    return getNeonAccounts(searchFields, neonAccountDict=neonAccountDict)


####################################################################
# Get all accounts in neon with Discourse IDs but no memberships
####################################################################
def getOrphanDiscourseAccounts(neonAccountDict=None):
    searchFields = [
        {"field": "Membership Expiration Date", "operator": "BLANK"},
        {"field": "DiscourseID", "operator": "NOT_BLANK"},
    ]

    return getNeonAccounts(searchFields, neonAccountDict=neonAccountDict)


####################################################################
# Get all members in Neon without subscription details
# Should we make a synthetic type for "Members" and combine this with getByType?
####################################################################
def getMembersFast(neonAccountDict=None):
    searchFields = [{"field": "Membership Expiration Date", "operator": "NOT_BLANK"}]

    return getNeonAccounts(searchFields, neonAccountDict=neonAccountDict)


####################################################################
# Get all accounts of a given type in Neon without subscription details
####################################################################
def getAccountsByType(type: str, neonAccountDict=None):
    searchFields = [{"field": "Individual Type", "operator": "EQUAL", "value": type}]

    return getNeonAccounts(searchFields, neonAccountDict=neonAccountDict)


####################################################################
# Get all staf and current/past members from Neon, incuding detailed subscription info
####################################################################
def getRealAccounts():
    accountCount = 0
    activeSubscriptions = 0

    neonAccountDict = getMembersFast()
    # Special accounts might not have any membership records
    neonAccountDict = getAccountsByType(STAFF_TYPE, neonAccountDict=neonAccountDict)
    neonAccountDict = getAccountsByType(INSTRUCTOR_TYPE, neonAccountDict=neonAccountDict)
    neonAccountDict = getAccountsByType(ONDUTY_TYPE, neonAccountDict=neonAccountDict)
    neonAccountDict = getAccountsByType(ONDUTY_TYPE_CERAMICS, neonAccountDict=neonAccountDict)
    neonAccountDict = getAccountsByType(LEAD_TYPE, neonAccountDict=neonAccountDict)

    # former Staff accounts might not have any membership records
    neonAccountDict = getOrphanDiscourseAccounts(neonAccountDict=neonAccountDict)
    neonAccountDict = getOrphanOpAccounts(neonAccountDict=neonAccountDict)

    # some progress logging
    num_pings = 10
    num_loops = len(neonAccountDict)
    loops_per_ping = num_loops / num_pings
    progress_per_ping = 100 / num_pings
    progress = 0
    counter = 0

    accounts_to_fetch = []
    for account in neonAccountDict:
        accountCount += 1

        # copy primary contact info to match search results format
        neonAccountDict[account][
            "fullName"
        ] = f"""{neonAccountDict[account].get("First Name")} {neonAccountDict[account].get("Last Name")}"""

        # fixup missing membership expiration dates so we don't have to keep checking for them
        if neonAccountDict[account].get("Membership Expiration Date") is None:
            neonAccountDict[account]["Membership Expiration Date"] = "1970-01-01"
            neonAccountDict[account]["validMembership"] = False
            continue

        # If Neon thinks the expiration date is in the past, it's surely in the past.  don't bother checking details.
        # NOTE that Neon sets "Membership Start Date" to start of the most recent membership term, not the oldest.  This means
        #     expired members that had a renewal will show incorrect start dates by our counting.
        #     I figure we won't need that data, so don't bother pulling membership details to correct it.
        if (
            datetime.datetime.strptime(
                neonAccountDict[account]["Membership Expiration Date"], "%Y-%m-%d"
            ).date()
            < yesterday
        ):
            neonAccountDict[account]["validMembership"] = False
            continue

        accounts_to_fetch.append(neonAccountDict[account])

    # Neon's rate limit is 10 req/sec; use 9 for headroom against sleep/network jitter
    rate_limiter = RateLimiter(per_second=9)
    logging.info("Fetching membership details for %s accounts", len(accounts_to_fetch))

    def fetch_with_rate_limit(account):
        rate_limiter.acquire()
        return appendMemberships(account)

    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(fetch_with_rate_limit, accounts_to_fetch))

    for account in results:
        neonAccountDict[account["Account ID"]] = account
        if account.get("validMembership"):
            activeSubscriptions += 1

    logging.info(
        "In %s Neon accounts we found %s active subscriptions",
        accountCount,
        activeSubscriptions,
    )

    return neonAccountDict


####################################################################
# MOCK: Get all staf and current/past members from Neon, incuding detailed subscription info
####################################################################
def getRealAccountsMock():
    return {
        '12af34e5': { # What does this value look like? Int/hex/string?
            'OpenPathID': '4321',
            'validMembership': True,
            'fullName': 'Cam Herringshaw',
        },
        '12a34': {
            'OpenPathID': '1234',
            'fullName': 'Test User',
        },
    }


####################################################################
# Helper function: is this Neon account marked with any type
####################################################################
def accountIsAnyType(account: dict):
    if account.get("individualTypes") is None:
        return False

    return True


####################################################################
# Helper function: is this Neon account marked with specified type
####################################################################
def accountIsType(account: dict, accountType: str):
    if account.get("individualTypes") is None:
        return False

    for type in account.get("individualTypes"):
        if type.get("name") == accountType:
            return True

    return False


####################################################################
# Helper function: does this user have access to Shaper Origin?
####################################################################
def accountHasShaperAccess(account: dict):
    # technically should check if this field contains a valid date...
    if account.get("Shaper Origin"):
        return True
    return False


####################################################################
# Helper function: does this user have access to Festool Domino and Makita Track Saw?
####################################################################
def accountHasDominoAccess(account: dict):
    # technically should check if this field contains a valid date...
    if account.get("Woodshop Specialty Tools"):
        return True
    return False


####################################################################
# Helper function: is this Neon subscriber allowed facility access?
####################################################################
def subscriberHasFacilityAccess(account: dict):
    """Whether a Neon account with a valid membership may enter the facility.

    Runs the same FACILITY_REQUIREMENT_CHECKS as accountHasFacilityAccess, then
    allowValidMembership, so the ceramics door and the daily counts follow the
    main door's rules.

    account: a Neon account dict. Returns True if no requirement check denies
    access and the membership is valid. Raises nothing.
    """
    if decisionChain([*FACILITY_REQUIREMENT_CHECKS, allowValidMembership], account):
        logging.debug(
            "Account %s is a subscriber with facility access", account.get("Account ID")
        )
        return True
    logging.debug(
        """
        Subscriber Account %s DOES NOT have access: 
        ValidMembership(%s),
        WaiverDate(%s)
        FacilityTourDate(%s)
        AccountSuspended(%s)
        """,
        account.get("Account ID"),
        account.get("validMembership"),
        account.get("WaiverDate"),
        account.get("FacilityTourDate"),
        account.get("AccessSuspended"),
    )
    return False

####################################################################
# Helper function: is this Neon subscriber allowed facility access?
####################################################################
def subscriberHasCeramicsAccess(account: dict):
    if (
        subscriberHasFacilityAccess(account)
        and account.get("ceramicsMembership")
        and account.get("CsiDate")
    ):
        logging.debug(
            "Account %s is a subscriber with ceramics access", account.get("Account ID")
        )
        return True
    logging.debug(
        """
        Subscriber Account %s DOES NOT have ceramics access: 
        FacilityAccess(%s),
        CeramicsMembership(%s),
        CsiDate(%s)
        """,
        account.get("Account ID"),
        subscriberHasFacilityAccess(account),
        account.get("ceramicsMembership"),
        account.get("CsiDate")
    )
    return False

####################################################################
# Facility access checks: each returns ALLOW, DENY, or PASS (no opinion)
####################################################################
ALLOW, PASS, DENY = "allow", "pass", "deny"

# CoWorking is a moderately permissive group - they can ride out subscription lapses, but not other membership requirements
def allowCoworkingWithLapsedMembership(account: dict):
    """Facility access check for CoWorking tenants whose membership has lapsed.

    Only reached once the waiver, tour and suspension checks have passed and
    the account has no valid membership. Logs a warning when it allows access.

    account: a Neon account dict. Returns ALLOW for CoWorking tenants, PASS
    for everyone else. Raises nothing.
    """
    if not accountIsType(account, COWORKING_TYPE):
        return PASS
    logging.warning(
        "Cowrking subscriber %s has access despite a lapsed membership.",
        account.get("fullName"),
    )
    return ALLOW

def allowStaff(account: dict):
    """Facility access check: Paid Staff are allowed in.

    account: a Neon account dict. Returns ALLOW or PASS. Raises nothing.
    """
    return ALLOW if accountIsType(account, STAFF_TYPE) else PASS

def allowSpaceLead(account: dict):
    """Facility access check: Space Leads are allowed in.

    account: a Neon account dict. Returns ALLOW or PASS. Raises nothing.
    """
    return ALLOW if accountIsType(account, LEAD_TYPE) else PASS

def denySuspended(account: dict):
    """Facility access check: accounts with AccessSuspended set are kept out.

    account: a Neon account dict. Returns DENY or PASS. Raises nothing.
    """
    return DENY if account.get("AccessSuspended") else PASS

def denyMissingWaiver(account: dict):
    """Facility access check: accounts without a signed waiver are kept out.

    account: a Neon account dict. Returns DENY or PASS. Raises nothing.
    """
    return DENY if not account.get("WaiverDate") else PASS

# Orientation is stored in FacilityTourDate
def denyMissingOrientation(account: dict):
    """Facility access check: accounts without an orientation are kept out.

    account: a Neon account dict. Returns DENY or PASS. Raises nothing.
    """
    return DENY if not account.get("FacilityTourDate") else PASS

def allowValidMembership(account: dict):
    """Facility access check: accounts with a valid membership are allowed in.

    account: a Neon account dict. Returns ALLOW or PASS. Raises nothing.
    """
    return ALLOW if account.get("validMembership") == True else PASS

# Requirements every non-staff account must meet; shared with subscriberHasFacilityAccess
FACILITY_REQUIREMENT_CHECKS = [
    denySuspended,
    denyMissingWaiver,
    denyMissingOrientation,
]

# Checked in order; the first answer other than PASS decides.
# allow... checks only return ALLOW or PASS; deny... checks only return DENY or PASS.
FACILITY_ACCESS_CHECKS = [
    allowStaff,
    allowSpaceLead,
    *FACILITY_REQUIREMENT_CHECKS,
    allowValidMembership,
    allowCoworkingWithLapsedMembership,
]

def decisionChain(chain: list, account: dict):
    """Run access checks in order; the first answer other than PASS decides.

    chain: a list of check functions, each taking a Neon account dict and
    returning ALLOW, DENY or PASS. account: a Neon account dict.

    Returns True if the first decisive check returns ALLOW, False if it returns
    DENY or if every check passes. Raises nothing.
    """
    for check in chain:
        decision = check(account)
        if decision != PASS:
            return decision == ALLOW
    return False

####################################################################
# Helper function: is this Neon account allowed facility access for any reason
####################################################################
def accountHasFacilityAccess(account: dict):
    """Whether a Neon account may enter the facility.

    Runs FACILITY_ACCESS_CHECKS in order and stops at the first check that
    returns ALLOW or DENY. If every check passes, access is denied.

    account: a Neon account dict. Returns True if access is allowed.
    Raises nothing.
    """
    return decisionChain(FACILITY_ACCESS_CHECKS, account)
