import json
from django.utils import timezone
from datetime import date, datetime, time, timedelta


def can_view_dashboard(user):
    return user.is_authenticated and user.role_id in (1, 'st', 7, 8)


def _local_midnight(day):
    midnight = datetime.combine(day, time.min)
    return timezone.make_aware(midnight, timezone.get_current_timezone()) if timezone.is_aware(timezone.now()) else midnight

def get_current_year():
    """
    Returns the current year using Django's timezone-aware local date.
    Safe for both USE_TZ=True and USE_TZ=False.
    """
    now = timezone.now()
    if timezone.is_aware(now):
        return timezone.localdate(now).year
    return now.year

def get_date_filters(request, strict=False):
    """
    Extracts date filters from request (GET, POST, or JSON body).
    Priority:
    1. Custom date range (start_date, end_date)
    2. Specific year (year)
    3. Default to current year

    Returns:
        Q object for filtering,
        Dict of active filter parameters for UI/Cache.
    """
    from django.db.models import Q

    # Try to get data from request
    params = {}
    if request.method == 'POST':
        if request.content_type == 'application/json':
            try:
                params = json.loads(request.body)
                if not isinstance(params, dict):
                    raise ValueError('Invalid filter payload')
            except (ValueError, TypeError):
                if strict:
                    raise ValueError('Invalid filter payload')
                params = {}
        else:
            params = request.POST
    else:
        params = request.GET

    year = params.get('year')
    start_date = params.get('start_date')
    end_date = params.get('end_date')

    active_filters = {}
    q_filter = Q()

    # Custom dates
    if start_date or end_date:
        try:
            if not (start_date and end_date):
                raise ValueError('Both dates are required')
            s_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            e_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            if s_date > e_date or (strict and (
                (e_date - s_date).days > 3650
                or s_date.year < 2023
                or e_date.year > get_current_year() + 1
            )):
                raise ValueError('Date range must be at most 10 years')
            q_filter = Q(dateheurecargaison__gte=_local_midnight(s_date),
                         dateheurecargaison__lt=_local_midnight(e_date + timedelta(days=1)))
            active_filters = {'start_date': start_date, 'end_date': end_date, 'mode': 'custom'}
        except (ValueError, TypeError, OverflowError):
            if strict:
                raise ValueError('Invalid date range')

    # Specific year
    if not active_filters and year:
        try:
            y = int(year)
            if strict and (y < 2023 or y > get_current_year() + 1):
                raise ValueError('Year is outside the available range')
            if not 1 <= y <= 9998:
                raise ValueError('Invalid year')
            q_filter = Q(dateheurecargaison__gte=_local_midnight(date(y, 1, 1)),
                         dateheurecargaison__lt=_local_midnight(date(y + 1, 1, 1)))
            active_filters = {'year': y, 'mode': 'year'}
        except (ValueError, TypeError):
            if strict:
                raise ValueError('Invalid year')

    # Default to current year
    if not active_filters:
        y = get_current_year()
        q_filter = Q(dateheurecargaison__gte=_local_midnight(date(y, 1, 1)),
                     dateheurecargaison__lt=_local_midnight(date(y + 1, 1, 1)))
        active_filters = {'year': y, 'mode': 'year'}

    # Get total list of years (2023 to current+1)
    current_y = get_current_year()
    available_years = list(range(2023, current_y + 2))
    available_years.reverse()
    active_filters['available_years'] = available_years

    return q_filter, active_filters

def get_current_year_range():
    """
    Returns (year_start, year_end) for the current calendar year.
    year_start = Jan 1 of current year
    year_end = Jan 1 of next year (exclusive)
    """
    current_year = get_current_year()
    year_start = date(current_year, 1, 1)
    year_end = date(current_year + 1, 1, 1)
    return year_start, year_end

def get_current_year_range_filter(field_name='dateheurecargaison'):
    """
    Returns a dictionary for filtering a queryset by the current calendar year range.
    Example usage: Cargaison.objects.filter(**get_current_year_range_filter())
    Uses end-exclusive range (>= year_start and < year_end).
    """
    start, end = get_current_year_range()
    return {
        f'{field_name}__gte': start,
        f'{field_name}__lt': end,
    }
