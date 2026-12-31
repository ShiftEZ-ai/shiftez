"""What a maximum counts where the number of a person changes inside a period: a judge that knows one sentence, and nothing of the code.

On each day one number holds for a person. The number that holds on the last day of work in a period counts all work of the
period; a number that held only before counts the work done while it held. Work on a day without a number is nobody's.
A night is work of the day on which it starts. An advice never replaces a must: each strength is judged by itself."""
from collections import Counter


def counted(periods, days, holds):
    """How often each (number, days of work) is counted. `holds(day)`: the numbers of that day that have one strength: one, or none
    under "No limit" or without a line. A number of the other strength has no place there, or it would count and end this one's work."""
    out = Counter()
    for first, end in periods:
        worked = [day for day in sorted(days) if first <= day < end and holds(day)]
        for number in {number for day in worked for number in holds(day)}:
            its_own = [day for day in worked if number in holds(day)]
            out[number, len(worked if number in holds(worked[-1]) else its_own)] += 1
    return out
