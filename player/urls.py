from django.urls import path
from booking import scheduled_gig_views

from . import views
from . import wizard_views
from . import queue_views
from .group_feature_views import group_features

urlpatterns = [
    path('', views.home, name='song_list'),
    path('privacy/', views.privacy_policy, name='privacy_policy'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('groups/select/', views.group_select, name='group_select'),
    path('groups/<int:group_id>/logo/', views.group_logo, name='group_logo'),
    path('songs/available/', views.group_songs, name='group_songs'),
    path('songs/upload/', views.song_upload, name='song_upload'),
    # New Song Wizard (must come before songs/<str:song_name>/ to avoid matching "new" as a song name)
    path('songs/new/', wizard_views.wizard_start, name='wizard_start'),
    path('songs/new/<int:wizard_id>/step/<str:step_name>/', wizard_views.wizard_step, name='wizard_step'),
    path('songs/new/<int:wizard_id>/cancel/', wizard_views.wizard_cancel, name='wizard_cancel'),
    path('songs/<str:song_name>/remove-from-catalog/', views.catalog_song_remove, name='catalog_song_remove'),
    path('songs/<str:song_name>/delete/', views.song_delete, name='song_delete'),
    path('songs/<str:song_name>/edit/', views.song_edit, name='song_edit'),
    path('songs/<str:song_name>/download/', views.song_download_zip, name='song_download_zip'),
    path('songs/<str:song_name>/pitch/', views.song_pitch_update, name='song_pitch_update'),
    path('songs/<str:song_name>/readiness/', views.song_readiness_update, name='song_readiness_update'),
    path('songs/<str:song_name>/status/', views.song_status_update, name='song_status_update'),
    path('api/celebrations/<int:group_song_id>/dismiss/', views.celebration_dismiss, name='celebration_dismiss'),
    path('api/songs/<str:song_name>/pitch/status/', views.song_pitch_status, name='song_pitch_status'),
    path('songs/<str:song_name>/', views.song_player, name='song_player'),
    path(
        'api/songs/<str:song_name>/tracks/<str:track_filename>/audio/',
        views.track_audio,
        name='track_audio',
    ),
    path(
        'api/songs/<str:song_name>/tracks/<str:track_filename>/waveform/',
        views.track_waveform,
        name='track_waveform',
    ),
    # Setlists
    path('setlists/', views.setlist_list, name='setlist_list'),
    path('setlists/new/', views.setlist_create, name='setlist_create'),
    path('setlists/<int:setlist_id>/edit/', views.setlist_edit, name='setlist_edit'),
    path('setlists/<int:setlist_id>/delete/', views.setlist_delete, name='setlist_delete'),
    path('setlists/<int:setlist_id>/play/', views.setlist_player, name='setlist_player'),
    path('setlists/import/spotify/', views.setlist_import_spotify, name='setlist_import_spotify'),
    path('setlists/<int:setlist_id>/export-spotify/', views.setlist_export_spotify, name='setlist_export_spotify'),
    path('setlists/<int:setlist_id>/export/', views.setlist_export, name='setlist_export'),
    path('setlists/<int:setlist_id>/export-midi/', views.setlist_export_midi, name='setlist_export_midi'),
    # Spotify OAuth
    path('spotify/connect/', views.spotify_connect, name='spotify_connect'),
    path('spotify/callback/', views.spotify_callback, name='spotify_callback'),
    path('spotify/disconnect/', views.spotify_disconnect, name='spotify_disconnect'),
    path('api/spotify/search-track/', views.spotify_track_search_api, name='spotify_track_search_api'),
    # Lyrics
    path('lyrics/', views.lyrics_home, name='lyrics_home'),
    path('lyrics/setlists/<int:setlist_id>/', views.lyrics_setlist_player, name='lyrics_setlist_player'),
    path('lyrics/songs/<str:song_name>/', views.lyrics_song_player, name='lyrics_song_player'),
    path('api/songs/<str:song_name>/master/audio/', views.master_audio, name='master_audio'),
    path('api/songs/<str:song_name>/master/waveform/', views.master_waveform, name='master_waveform'),
    path('api/songs/<str:song_name>/info/', views.song_info_api, name='song_info_api'),
    path('api/playback-preferences/', views.playback_preferences, name='playback_preferences'),
    path('api/songs/<str:song_name>/links/', views.song_links_update, name='song_links_update'),
    # Calendar
    path('calendar/', views.calendar_view, name='calendar'),
    path('calendar/sources/', views.calendar_sources, name='calendar_sources'),
    path('gigs/', scheduled_gig_views.directory, name='gig_list'),
    path('gigs/new/', scheduled_gig_views.edit, name='gig_create'),
    path('gigs/<int:gig_id>/', scheduled_gig_views.detail, name='gig_detail'),
    path('gigs/<int:gig_id>/edit/', scheduled_gig_views.edit, name='gig_edit'),
    path('gigs/<int:gig_id>/cancel/', scheduled_gig_views.cancel, name='gig_cancel'),
    # Download Tracks
    path('download-tracks/', views.download_tracks, name='download_tracks'),
    path('api/download-tracks/search/', views.download_tracks_search, name='download_tracks_search'),
    path('api/download-tracks/preview/<str:video_id>/', views.download_tracks_preview, name='download_tracks_preview'),
    path('api/download-tracks/flac/<str:video_id>/', views.download_tracks_flac, name='download_tracks_flac'),
    # Queue
    path('queue/', queue_views.queue_list, name='queue_list'),
    path('queue/clear/', queue_views.queue_clear, name='queue_clear'),
    path('queue/<int:job_id>/pause/', queue_views.queue_pause, name='queue_pause'),
    path('queue/<int:job_id>/resume/', queue_views.queue_resume, name='queue_resume'),
    path('queue/<int:job_id>/status/', queue_views.queue_job_status, name='queue_job_status'),
    path('api/queue/notifications/', queue_views.queue_notifications, name='queue_notifications'),
    # Attributions
    path('attributions/', views.attributions, name='attributions'),
    # Admin console
    path('admin-console/', views.admin_home, name='admin_home'),
    path('admin-console/users/', views.admin_users, name='admin_users'),
    path('admin-console/settings/', views.admin_settings, name='admin_settings'),
    path('admin-console/groups/', views.admin_groups, name='admin_groups'),
    path('admin-console/groups/new/', views.admin_group_edit, name='admin_group_add'),
    path('admin-console/groups/<int:group_id>/', views.admin_group_edit, name='admin_group_edit'),
    path('admin-console/groups/<int:group_id>/features/', group_features, name='admin_group_features'),
    path('admin-console/add/', views.admin_user_add, name='admin_user_add'),
    path('admin-console/<int:user_id>/edit/', views.admin_user_edit, name='admin_user_edit'),
    path('admin-console/<int:user_id>/delete/', views.admin_user_delete, name='admin_user_delete'),
    # New Song Wizard API endpoints
    path('api/songs/new/<int:wizard_id>/task-status/', wizard_views.wizard_task_status, name='wizard_task_status'),
    path('api/songs/new/<int:wizard_id>/youtube-search/', wizard_views.wizard_youtube_search, name='wizard_youtube_search'),
    path('api/songs/new/<int:wizard_id>/download/', wizard_views.wizard_start_download, name='wizard_start_download'),
    path('api/songs/new/<int:wizard_id>/upload/', wizard_views.wizard_upload_files, name='wizard_upload_files'),
    path('api/songs/new/<int:wizard_id>/detect-beats/', wizard_views.wizard_detect_beats, name='wizard_detect_beats'),
    path('api/songs/new/<int:wizard_id>/beats/', wizard_views.wizard_get_beats, name='wizard_get_beats'),
    path('api/songs/new/<int:wizard_id>/save-beats/', wizard_views.wizard_save_beats, name='wizard_save_beats'),
    path('api/songs/new/<int:wizard_id>/waveform/', wizard_views.wizard_waveform, name='wizard_waveform'),
    path('api/songs/new/<int:wizard_id>/quantize/', wizard_views.wizard_start_quantize, name='wizard_start_quantize'),
    path('api/songs/new/<int:wizard_id>/stem-audio/<str:stem_name>/', wizard_views.wizard_stem_audio, name='wizard_stem_audio'),
]
